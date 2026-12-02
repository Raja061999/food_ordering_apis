# 0039. Menu stock-overlay cache: crossing detection, read-version-first, after-commit bumps, flag-gated (8c-3b)

* Status: Accepted (built, flag default OFF; see "Rollout decision") · Date: 2026-11-13 · Phase 8c-3b
* Code:
  * migrations `0041` (`variant_portions` per distinct ingredient) and `0042` (`stock_thresholds`, `stock_moves`,
    `stock_crossed`);
  * `catalog/overlay_cache.py` (cache, bumper, bump requests), `catalog/overlay_verify.py`,
    `scripts/verify_menu_overlay.py`, job `menu.overlay_verify`;
  * `inventory/stock.py` (`Movements.hold_check` / tracking / `lock_menu_inputs`), `inventory/availability.py`;
  * `core/uow.py` (session after-commit hooks), `core/container.py`, `core/db.py`, `scheduler/jobs.py` + `runtime.py`;
  * `catalog/router_customer.py` (`_overlay`), the flag `menu.stock_overlay_cache`.
* Tests: `test_overlay_cache.py` (12), `test_overlay_property.py` (Hypothesis over writer sequences, drift checker,
  50 readers during sales), `tests/unit/test_stock_write_choke_point.py` (architecture).

## Context
8c-3a computes the menu's stock availability fresh on every request (one statement, ADR 0038). This was kept because
nothing invalidated a cached sold-out flag when stock moved. The question for 8c-3b: can a cache be made exact, and is
it worth it?

## Decision

### 1. What is cached
Per outlet, only **ids**:
* the sold-out variants (every stock-dependent variant: own recipe, or a combo resolved through its components);
* the products none of whose active variants can be made;
* the outlet's opening inputs (timezone, switch, status, hours, holidays from local yesterday to tomorrow).

`is_open_now` is computed at READ time from those inputs, so opening hours are never stale. No quantity reaches Redis.

* Key: `{env}:menu:overlay:{outlet}:v{OG}.{OO}.{CG}.{CO}`. The four versions are:
  * the global overlay version (recipe edits);
  * the outlet overlay version (stock crossings);
  * the catalog's global version (combo / product / variant edits);
  * the catalog's outlet version (manual switch, overrides, outlet edits: hours, holidays, open, status).
* TTL `STOCK_OVERLAY_CACHE_TTL_S` = 30 s.
* The manual switch and every other existing invalidation keep working unchanged. They already bump a catalog
  version that is part of the key, so nothing is bumped twice and nothing new can be missed.

### 2. Read-version-first + single flight
1. One Lua round trip reads the four versions and GETs the entry built from them.
2. On a miss, the reader computes and stores under **the versions it read first**.
3. A bump during the compute makes that entry unreachable: it is never served stale. The store is also skipped when
   the versions moved (`overlay_cache_misses_total{outcome="discarded"}`).

The stampede guard is the catalog cache's own (`catalog.cache.SingleFlight`, extracted for reuse). Redis down means the
8c-3a fresh path, never an error.

### 3. Bumps: after commit only
* Writers only RECORD a bump in the session (`request_bump` / `request_bump_all`).
* `UnitOfWork.commit` runs them after COMMIT through session-carried hooks. A rollback bumps nothing.
* Every process's sessions carry the bumper: `AppContainer` puts it in `session.info`, and scheduler jobs get the same
  info.
* **Failure window:** if a process dies between COMMIT and INCR, or Redis is down then, the bump is lost. The entry is
  stale until its TTL (30 s). `overlay_bump_failures_total` counts it, and the drift checker reports it.

### 4. Crossing detection (over-bump allowed, under-bump is a bug)
* For one ingredient, "can make one" changes only when its free quantity crosses the per-unit need of some variant
  using it.
* `stock_thresholds(items)` derives the distinct per-unit needs from **`recipe_per_unit`**, the same resolution as the
  sold-out rule, including combo sums for a shared ingredient. It is computed fresh inside the statement that already
  runs: there is no second cache to get wrong.
* A crossing in either direction bumps: `least(before, after) < t <= greatest(before, after)`.
* **Hold paths** (checkout, modify, cancel, release, POS send): `stock_moves` runs in the ONE statement the hold
  already ran after its row locks. It returns free-before, short (the net increase), and crossed (after = before -
  delta).
  * Statement count unchanged: checkout stays at 41.
  * A release now costs 1 statement (it had none): a release can un-sell a dish.
* **Every other move** (adjustment, wastage, GRN, transfer out / in / cancel, stock count):
  * the free quantities are read right after the locks (`lock(..., track=True)`);
  * `watch_levels` (every mover's last step) runs `stock_crossed` against them, still under the locks;
  * cost: +2 statements, +1 for a dispatch, which reuses the read.
* **Cooking:** free stock does not move, except when an expired batch is used; then it bumps unconditionally.
* **Recipe and combo edits** always change the menu inputs.
  * `lock_menu_inputs` locks the stock rows of every ingredient involved, at every outlet, in (item, outlet) order.
    That is consistent with the movers' item order, so it cannot deadlock.
  * A mover holding those rows commits before the edit. A mover that waited reads the new recipe.
  * Recipe edits bump globally. Combo edits rely on the catalog version bump.
  * There is no unit edit (units never change) and no tracked flag (no recipe = untracked).
* **Batch expiry:** a batch passing its use-by date is a time change with no write. The TTL bounds it, and the hourly
  expiry job bumps every outlet where a batch with stock reached EXPIRED. Holds have no time-based expiry.

### 5. Staleness bound
A served entry is never older than its versions. Changes without a write are bounded by **30 s**:
* a use-by midnight before the expiry job runs;
* a lost bump;
* a holiday added for a day beyond the stored window.

Opening hours are computed at read time.

### 6. Flag-gated rollout
* `menu.stock_overlay_cache`: OUTLET subject, default OFF. Canary by allowlist or percentage of outlets.
* Kill switch: immediate in-process; other processes follow by pub/sub at once, by `FLAG_POLL_INTERVAL_S` (2 s) poll,
  or by `FLAG_RESYNC_S` (60 s) resync if Redis is down.
* OFF = the 8c-3a path, byte for byte: no extra header, same statement count.

### 7. Drift checker
* `scripts/verify_menu_overlay.py` = job `menu.overlay_verify`, every 5 min, under the same per-job advisory lock as
  the scheduler.
* For every outlet it compares the cached entry with a fresh compute. Outlets whose versions moved during the check
  are skipped.
* It reports the gauge `overlay_drift` and the alert `MenuOverlayDrift`. It is read-only.

## Rollout decision
Measured against the FIXED fresh path (0041 / 0042), same load (PERFORMANCE.md 8c-3b):

| Metric | Fresh | Cached |
|---|---|---|
| DB statements/s | 1,217 | 111 (-91 %) |
| Menu rps | 220 | 289 (+31 %) |
| p50 | 163 ms | 109 ms |
| p99 | 907 ms | 837 ms (-8 %) |
| Hit ratio | - | 99.6 % |
| Bumps | - | 19/min |

The cache clearly wins on database load and throughput. It does not win on tail latency, which is one Python process
queueing. **The flag stays OFF by default.** The numbers justify a canary on a few outlets, watching `overlay_drift`,
`overlay_bump_failures_total` and the Redis pool (turning the cache on doubles Redis round trips per read, and the
pool already ran out under this load).

## Consequences
* The checkout hold statement does more work (thresholds), measured at +0.6 ms; checkout p99 was not measurably
  slower (A/B in PERFORMANCE.md).
* Admin stock moves cost +2 statements; the modify preview gains a read-only stock check (decision 4); a release costs
  +1.
* A chokepoint architecture test fails on any direct write to stock, batch, hold, recipe or combo rows outside the
  allowed functions.
