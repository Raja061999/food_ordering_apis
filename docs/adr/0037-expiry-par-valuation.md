# 0037. Expired stock is not usable; alert-only expiry watch; par level; low-stock digest; batch-cost valuation (8c-2)

* Status: Accepted · Date: 2026-11-12 · Phase 8c-2 (Part 0 + D1-D5; 8c-3: menu sold-out from stock)
* Code:
  * Part 0: migration `0038` (`outlet_local_date`, `inventory_batch_expired`), `app/modules/inventory/expiry.py`,
    `stock.py` (`Movements.lock` reads the expired quantity, `take(expired=...)`), `strategies.py` (`plan(last=)`),
    `transfers.py`, `purchasing/receiving.py`;
  * migration `0039`; `inventory/expiry_watch.py`, `purchasing/digest.py`, `purchasing/suggestions.py`,
    `inventory/valuation_report.py`, `inventory/verification.py` + `scripts/verify_inventory.py`; the jobs in
    `scheduler/registry.py`; `docker/prometheus/alerts/inventory.yml`.
* Tests: `test_expired_stock.py` (5), `test_expiry_watch.py` (6), `test_expiry_watch_concurrency.py` (4),
  `test_par_and_digest.py` (4), `test_valuation.py` (4), `test_valuation_queries.py` (1, pinned),
  `tests/unit/test_expiry_par_units.py` (4, Hypothesis).

## Context
FEFO takes the batch that expires first, and an expired batch expires earliest: until Part 0 the system SOLD and
COOKED yesterday's milk first, and counted it as available. An alert-only expiry job is only safe once that is fixed.
Reorder suggestions used 2 x the reorder level as a placeholder for a par level; the valuation report was missing.

## Decision

### Part 0. One definition of "expired", in the database
* `inventory_batch_expired(expires_on, outlet_id)` = `expires_on < outlet_local_date(outlet_id)`;
  `outlet_local_date` = `(now() AT TIME ZONE outlets.timezone)::date`. **Use-by is inclusive**: usable for the whole
  of its day, expired from the next LOCAL midnight. No use-by date = never expires. The DB clock, never the app's (a
  skewed pod cannot sell yesterday's stock); `now()` is the transaction's start, so one transaction sees one date.
* Every reader builds on it (`inventory.expiry`): the availability check (a hold needs on_hand - **expired** -
  reserved; the expired part is a correlated subquery IN the statement that locks the stock rows: no extra round
  trip, statement counts unchanged), cooking, transfers, receiving (it was the app clock), the expiry job, the
  valuation, suggestions.
* How each deduction treats expired batches (`ExpiredBatches`): **cooking LAST_RESORT** (usable batches first in rule
  order; an expired one only when a hold placed before its use-by midnight outlived the usable stock: the food was
  sold while usable and is being cooked now; counted in `inventory_expired_consumed_total`, alert
  `InventoryExpiredStockCooked`); **transfers EXCLUDE** (expired food never travels; only usable free stock may be
  sent); **wastage / count losses / adjust down BY_RULE** (what is binned is typically the expired stock).
* `expires_on` is written only when a batch is created: no code path edits it. A trigger still resets the alert stage
  if anything (an ops correction) changes it.

### D1. Par level
* `inventory_stock.par_level` (NULL = not set) + CHECK `par_level IS NULL OR par_level >= reorder_level` (NOT VALID,
  then VALIDATE). Set with the reorder level (`PUT .../stock/{item}/reorder-level`, optimistic version, 409 stale):
  omitted = kept, null = cleared. The service checks first (422 PAR_BELOW_REORDER) whichever of the two moves; the
  CHECK's IntegrityError (a race) maps to the same 422 inside a savepoint, never a 500.
* Suggestions: target = par (`target_source: PAR`) or 2 x reorder (`HEURISTIC`); available = **usable** (on hand -
  expired - held); need = target - available - on order; listed only when available < reorder AND need > 0, so what is
  already on order is never suggested twice. ONE function (`purchasing.suggestions.suggestions`) serves the route and
  the digest (parity test).
* Deviation from the request ("target - on_hand - open PO"): available, not on_hand, as in 8b-1: held stock is already
  sold and expired stock will not be cooked, so subtracting on_hand would under-order.

### D2. The expiry watch (`inventory.expiry_watch`, hourly), alert-only
* `inventory_batches.expiry_alert_stage` NONE -> SOON -> EXPIRED, monotonic (trigger refuses a step back). SOON =
  within the item's `expiry_warn_days` (NULL: `INVENTORY_EXPIRY_WARN_DAYS` = 2); EXPIRED = the shared predicate.
* Per chunk (`INVENTORY_JOB_BATCH` = 500), ONE statement: `WITH cand AS (SELECT ... FOR UPDATE OF b SKIP LOCKED
  LIMIT n) UPDATE ... SET stage = target WHERE stage below target RETURNING ...`, and the outbox rows from that
  RETURNING in the SAME transaction: a crash loses or duplicates nothing. A missed run jumps NONE -> EXPIRED. Only
  batches with stock left; a batch consumed to 0 is never a candidate. A transfer's destination batch starts at NONE.
* Zombie leaders: 20 concurrent runs give one alert per (batch, stage): a row is locked by one run; a run that reaches
  it after that COMMIT re-checks the stage (EvalPlanQual) and drops it. SKIP LOCKED: a batch a deduction is writing
  is skipped, never waited for, and alerted next run. The stage is not part of the ORM version, so the job never fails
  a deduction's compare-and-set.
* `BatchesExpiring` per (outlet, stage) per chunk, key = the outlet, at most 200 entries + `total_count` +
  `truncated` (never near the broker's size limit), no PII, unknown cost = `value_paise: null`.
* Scan: partial index `ix_inventory_batches_expiry_watch (expires_on, id) WHERE qty_remaining > 0 AND expires_on IS
  NOT NULL AND expiry_alert_stage <> 'EXPIRED'` (CONCURRENTLY), range-bounded by the furthest local date on Earth
  (Pacific/Kiritimati, UTC+14) + the longest warning window: no outlet's date exceeds it, so the bound is sargable and
  the exact per-outlet predicate runs on a small range.
* Scheduler conventions (4b): the `scheduled_for` fence, grace 30 min (a missed hour is caught up anyway: stages are
  state, not slots), SET LOCAL statement 15 s / lock 1 s, `INVENTORY_JOB_MAX_RUNTIME_S`, `still_leader()` before every
  chunk; metrics `inventory_expiry_alerts_total{stage}`, `inventory_expiry_unalerted_expired_batches`, the job lag
  histogram; alerts `InventoryExpiryWatchFailing`, `InventoryExpiredUnalerted`.
* **Why alert-only:** throwing food away is a person's decision (it may be relabelled, staff-meal, or the date was
  wrong), and an automatic write-off could hide theft. It is SAFE only because Part 0 makes expired stock unsellable.

### D3. The low-stock digest (`inventory.low_stock_digest`, hourly)
* An ACTIVE outlet whose local time is at or past `INVENTORY_DIGEST_LOCAL_HOUR` (8) and has no digest for its local
  date gets one: per outlet, ONE transaction computes the suggestion list, `INSERT inventory_digest_runs (outlet,
  local_date, kind) ON CONFLICT DO NOTHING RETURNING`, then the outbox row. No row = done already (rerun, zombie, two
  at once: the second waits on the unique index and inserts nothing). Nothing low = a run row (items 0), no event.
* `LowStockDigest`: key = the outlet, at most 200 entries + total_count + truncated, each with `expired_qty`, target,
  target_source, on order, need, packs, supplier code (never contacts). `StockLow` (instant, once per crossing) is
  unchanged. Run rows are pruned by retention (`INVENTORY_DIGEST_RUN_RETENTION_DAYS` = 30).

### D4. Valuation (`inventory:valuation_read`)
* A new permission, not implied by inventory:read (the kitchen sees stock, not what it cost): ACCOUNTANT,
  INVENTORY_MANAGER, OUTLET_MANAGER (own outlets), ADMIN. Granted to existing system roles by migration 0039
  (idempotent); the cache is bumped by `seed_rbac.py` and the startup fingerprint. The batch cost fields of the stock
  read (`GET .../stock/{item}`) were visible to inventory:read: they are now null without the permission.
* Costing method **BATCH_COST**: each batch remaining x cost / received, half up ONCE per batch (the SQL equals
  `batch_value`, tested on 3,000 random inputs); items = sum of their batches, totals = sum of items. Per item: on
  hand, usable costed qty + value, uncosted qty, EXPIRED qty + value apart (not a usable asset), unbatched_qty.
* Totals: a separate aggregate over the FULL set (never the page). Keyset by item code; fixed statements (4 for 1 or
  500 items). `Cache-Control: no-store`. Pages are not a point-in-time snapshot (each reads committed data when it
  runs); a consistent snapshot would need one REPEATABLE READ export (Phase 11).
* Head office: per-outlet totals only, keyset by outlet code, filtered to the caller's `outlet_scope`: another outlet
  is absent, not an error.
* `unbatched_qty != 0` = drift: `verify_inventory` (script + daily `inventory.verify` job: on_hand = batches,
  reserved = HELD hold lines) feeds `inventory_unbatched_drift_items` and the critical alert.

### D5. Not in 8c-2
As-of valuation (needs values in the ledger), CSV/Excel export (Phase 11), automatic write-off, consumers of these
events (notifications, Phase 9/10).

## Consequences
* An order held over its batch's use-by midnight is still cooked (from the expired batch, as a last resort, visible in
  a metric): refusing would strand a paid order mid-kitchen. The alternative (re-check holds at midnight) is 8c-3's
  sold-out work.
* The stock list's `available` (8a) still means on_hand - reserved, as `StockLow` does: only holds, suggestions, the
  digest and the valuation use usable stock. Open item: show expired_qty on the stock read (8c-3).
* Other values remain visible with inventory:read (wastage / transfer / count values, the supplier's last price on
  suggestions): listed as an open item, not gated here.
