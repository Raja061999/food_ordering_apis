# 0044. Rider pay: earnings from versioned rate cards, a waiting room for unpriced deliveries, capped shortfall deductions, maker-checker adjustments (9c-2a)

* Status: **Accepted (2026-12-01)**. Written while Docker was down (2026-11-23); verified 2026-11-27 .. 12-01: database,
  concurrency, mutation, real-Kafka and EXPLAIN checks, the Linux replay and a live run with the real processes
  (docs/PROGRESS.md, Phase 9c-2b-2 section). The numbers below are from those runs.
* Date: 2026-11-23 · Phase 9c-2a (after 9c-1 COD cash, ADR 0043; payouts are 9c-2b).
* Migration: 0046 (down 0045). Unshared and never applied anywhere, so it was edited in place for the answers below.
* Code:
  * `delivery/earnings.py`: the rule (EarningRule Strategy, DistanceRateCard), `record_earning` (the consumer write),
    `price_pending`, the rate cards (`RateCards.publish` / `list`), the earnings reads;
  * `delivery/pay_facts.py`: the pay facts measured inside the finishing UPDATE;
  * `delivery/earnings_consumer.py`: the `rider-earnings` consumer (COMMUTATIVE);
  * `delivery/settlement.py`: the variance review (`resolve`), adjustments (request / decide / expire);
  * `delivery/pay_jobs.py`: the verifier, the pending sweep;
  * `delivery/router_pay.py`, `router_rider.py` (`GET /rider/earnings`), `pay_schemas.py`;
  * `core/locks.py`: the `RIDER_RATE_CARDS` advisory namespace and its shared form.
* Routes (admin surface, `/admin/outlets/{o}` unless noted):
  * `GET /admin/rider/earnings` (the rider's own; no id);
  * `GET/POST /rider-rate-cards`, `GET /riders/{r}/earnings`;
  * `GET /rider-cash/review`, `POST /rider-cash/variances/{v}/resolve`;
  * `POST /riders/{r}/adjustments`, `GET /rider-adjustments`, `POST /rider-adjustments/{a}/approve|reject`
    (Idempotency-Key on all three writes).
* Jobs: `delivery.earnings_verify` (daily 04:30), `delivery.earnings_pending` (10 min), `delivery.adjustments_expire`
  (hourly). Script: `scripts/verify_rider_earnings.py`. Alerts: `RiderEarningsDrift`, `RiderEarningsWaitingForCard`.
* Tests: `test_rider_pay.py`, `test_rider_pay_concurrency.py`, `test_rider_pay_db_guards.py` (as the app role),
  `test_rider_pay_parity.py` (the formula executed by Postgres), `test_rider_pay_units.py`.

## Context
* 9c-1 records the COD cash a rider holds and the shortfall of a short deposit, but nothing pays the rider, and an open
  shortfall stays open forever: no one can decide it.
* The rider's pay must be exact (integer paise), recomputable after the fact, unaffected by later changes (a new rate
  card, a moved outlet, an edited address), exactly once per delivery under an at-least-once broker, and kept off the
  deliver hot path (its statement count is pinned).
* Taking money from a rider's earnings is a labour-law question in India (deductions from wages). The 50 % cap and
  the reviewer requirement are a placeholder **pending HR / legal**; the cap is a setting.

## Decision

### 1. Earnings are written by a consumer, exactly once (question 1)
* `deliver` / `fail` write their outbox event in the same transaction as the finish; the `rider-earnings` consumer
  (an `IdempotentDbConsumer`, group `rider-earnings`, in the delivery worker) prices the delivery.
* Ordering policy: **COMMUTATIVE + a DB-state gate**, declared on the class. The write reads the delivery's CURRENT
  row (a DELIVERED / FAILED row and its pay facts never change again) and the card in force at its `finished_at`, so
  the order of events and duplicates do not matter.
* Exactly once has three layers: the consumer's dedupe marker (`processed_events`, same transaction), an existence
  check under the rider row lock, and **`UNIQUE (delivery_id, kind)`** on `rider_earnings_ledger` as the backstop.
  `delivery_id` is set only on EARNING rows (CHECK `earning_shape`), so an at-least-once consumer cannot pay twice
  even if the marker is lost. Answer to question 1: **yes**, changed from a partial unique index to this constraint.
* A reattempt after a failure is a new delivery row: the failed attempt and the successful reattempt each get one
  EARNING.

### 2. Which card applies, and why a later card never changes a past earning (question 2)
* **The card is chosen by the delivery's `finished_at`**: the DELIVERED instant for a delivered order, the FAILED
  instant for a failure (not `accepted_at`, not the consumer's clock). It is the delivery outlet's newest card with
  `effective_from <= finished_at` (one backward probe of `uq_rider_rate_cards_outlet_from`).
* The EARNING row stores `rate_card_id`, `straight_m` and a `breakdown` holding every input (base, per-km, included
  metres, road factor, straight and road metres, the outcome, the attempt proof, `finished_at`, the rule's name), so
  it can be recomputed and audited without the card.
* Cards are **append-only** (trigger): a change is a new card. The verifier re-prices every EARNING from its card and
  the delivery's stored facts, and checks that the card it names is the one in force at `finished_at`.
* **Race closed by a lock:** `effective_from` defaults to the database clock. Without a lock, a card committed just
  after the consumer read the cards could carry an `effective_from` earlier than a delivery the consumer had just
  priced with the old card. So an outlet's card set has an advisory lock (`RIDER_RATE_CARDS`): pricing takes it
  SHARED, a publish takes it EXCLUSIVE and reads the clock (`clock_timestamp()`) after the wait. The start of a new
  card is therefore always later than any delivery already priced.
* Tested: `test_a_new_card_never_changes_a_past_earning` publishes a dearer card and moves the outlet 5 km. The old
  earning and its stored distance are unchanged, the verifier is clean, and the next delivery uses the new card.

### 3. No rate card: a waiting room, not a zero in the ledger (question 3)
* **The first version wrote an EARNING of 0** with breakdown `{"unpriced": "NO_RATE_CARD"}` into the append-only
  ledger, with an adjustment as the fix. It was chosen to keep the ledger complete (every finished delivery has a
  row) and avoid a second table. But it puts a non-fact into an immutable ledger and leaves the real pay to a manual
  adjustment. Answer to question 3: **changed** as asked.
* Now a delivery with no card in force is written to **`rider_earnings_pending`**: a small, mutable table, keyed by
  the delivery, with the rider, the delivery's outlet, `finished_at` and the reason. Nothing changes on the rider's
  balances. Signals: metric `rider_earnings_total{outcome="pending"}`, gauges `rider_earnings_pending` /
  `rider_earnings_pending_oldest_seconds`, alert `RiderEarningsWaitingForCard` (oldest > 1 h for 15 min).
* It is priced automatically when a card covering its `finished_at` appears, by two paths:
  * the card publish prices up to 500 waiting deliveries in its own transaction (`priced_pending` in the response);
  * the `delivery.earnings_pending` job (every 10 minutes) prices the rest, outlet by outlet, each in one
    transaction under that outlet's exclusive card lock.
* Each pending row is DELETED in the transaction that writes its EARNING. Both paths are idempotent: an
  already-paid delivery only loses its stale row, and a re-run finds nothing.
* A card that covers a past delivery must be back-dated. **Rule:** `effective_from` in the past is allowed only
  BEFORE the outlet's earliest card; otherwise 422.
  * Why that is safe: every delivery finished before the earliest card had no card in force, so it is waiting, not
    paid.
  * Every delivery after the earliest card was priced by a card that stays in force for it.
  * A back-dated card can therefore only ever price waiting deliveries. No scan of past earnings is needed.
* The verifier counts a waiting delivery as accounted for. It reports a waiting row that is also paid, and one that
  a card has covered for longer than the lag.

### 4. Distance and the failed-attempt pay (question 4)
* **"Road km" is an estimate:** the straight line from the OUTLET to the DROP-OFF times the card's road factor
  (basis points; default `DELIVERY_ETA_ROAD_FACTOR` = 1.35, the factor the ETA uses). The rider's GPS path is never
  used: it is noisy, private (9b-2) and gameable.
* The straight line is **measured once and stored on the delivery** (`deliveries.straight_m`), inside the UPDATE that
  finishes it: a correlated `ST_Distance` subquery on the two geographies (WGS84 spheroid), rounded to a metre. That
  costs **zero extra statements** on the deliver / fail path. A moved outlet or an edited address never re-prices a
  delivery. Before this change the consumer computed it at consume time (a haversine in Python); answer to
  question 4: **changed**.
* A delivery finished before 0046 has `straight_m` NULL and is never paid by this path (`outcome="legacy"`).
  * Why that matters: the consumer group starts at the earliest retained offset, so the first deploy replays the old
    events. Those deliveries are acknowledged, not priced.
  * The verifier ignores them.
* **Failed-attempt pay needs proof of an attempt at the door**, captured in the same finishing UPDATE:
  * the fail reason is a door reason: CUSTOMER_UNREACHABLE, WRONG_ADDRESS, CUSTOMER_REFUSED or UNSAFE_LOCATION.
    VEHICLE_BREAKDOWN and OTHER never reached the door;
  * the rider's latest fix (`rider_positions`) was **received by the server** within
    `DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS` (300). Server receive time is used, so a device clock cannot fake
    freshness;
  * that fix was within `DELIVERY_ATTEMPT_RADIUS_M` (150 m) of the drop-off.
* Stored: `attempt_m` (the distance, NULL when there was no fresh fix) and `attempt_proven`. Proven pays
  `failed_attempt_paise`; not proven pays 0 (`outcome="failed_unproven"`). A dispatcher who knows better grants it
  through an EARNINGS adjustment (maker-checker).
* Only a distance is stored, never the rider's point (PII rule of 9b).
* Limits: a spoofed GPS position defeats the proof (as it defeats tracking); call logs or a photo (9c-3) would be
  stronger proof. **Open item (ops):** should VEHICLE_BREAKDOWN pay something?

### 5. The pay rule (integers only)
* DELIVERED: `base + half_up(max(0, road_m - included_m) * per_km / 1000)`, where
  `road_m = half_up(straight_m * road_factor_bp / 10000)`.
* FAILED: `failed_attempt_paise` if proven, else 0.
* Strategy `EarningRule` (`DistanceRateCard` today). The verifier mirrors it in SQL (`PRICE_SQL`), and a parity test
  checks the two against each other on 400 Hypothesis cases plus edge cases: as a unit test (Python evaluation), and
  executed by Postgres (`test_rider_pay_parity.py`). Result: **passed** (the 407 cases agree).

### 6. Shortfall deduction (question 5)
* **The cap's base is the PAY PERIOD**, not each earning credit:
  `cap = RIDER_DEDUCTION_MAX_PCT (50) % of earned_period_paise - deducted_period_paise`, never above the earnings
  balance, never below 0.
  * `earned_period_paise` counts EARNING rows since the last payout. It resets at payout (9c-2b); until 9c-2b ships
    the period is "since the rider joined".
  * Adjustments are not "earned" for the cap.
* A DEDUCT of `amount` writes, in ONE transaction under the rider lock:
  * a cash RESOLUTION row (`shortfall_paise = -deducted`);
  * an earnings DEDUCTION row (`amount_paise = -deducted`, negative, one per resolution: UNIQUE `cash_entry_id`);
  * the rider's `earnings_balance_paise -= deducted`, `deducted_period_paise += deducted` and
    `shortfall_open_paise -= deducted`.
* **The remainder carries forward:** a DEDUCT above the cap now deducts the cap and leaves the rest open on the
  variance (response `capped: true`, `requested_paise`, `amount_paise`, `open_paise`; the variance stays in the
  review queue). Before this change an over-cap DEDUCT was refused with 409; answer to question 5: **changed**.
  * Only the amount actually deducted lowers `shortfall_open_paise`.
  * A cap of 0 is still 409 RIDER_DEDUCTION_CAP: no zero-amount decision is recorded.
  * Nothing is deducted automatically later: a reviewer decides again (when the rider has earned more), or WAIVEs.
* CHECKs: `earnings_balance_paise >= 0`, `earned_period_paise >= 0`,
  `deducted_period_paise BETWEEN 0 AND earned_period_paise`.
* A RESOLUTION is guarded by a database trigger, `rider_cash_resolution_check`, on INSERT:
  * it names a VARIANCE of the same rider;
  * four eyes: neither the counting cashier nor the rider;
  * never on a reversed variance;
  * CONFIRM only for an overage, and once;
  * never past the shortfall.
  * The trigger locks the variance row FOR NO KEY UPDATE, so two decisions on one variance take turns even without
    the application's lock.

### 7. Lock order (question 6)
The global order: **outlet rate-card advisory lock -> order -> delivery -> offer -> adjustment -> rider (id order,
all at once) -> variance row -> POS shift.** Every path takes a subset of these locks, in this order:

| Path | Locks, in order |
|---|---|
| deliver / confirm / fail | order -> delivery -> offer -> rider |
| deposit / reversal (9c-1) | rider -> POS shift (FOR SHARE) |
| resolve | rider -> variance row (the trigger). **No POS shift**: a resolution moves no drawer cash |
| adjustment approve | adjustment -> rider |
| consumer (earning) | rate cards (SHARED) -> rider |
| card publish / pending sweep | rate cards (EXCLUSIVE) -> riders (all at once, id order) |

* No path takes a rider and then an adjustment, a variance and then a rider, or a shift and then a rider, so there
  is no cycle. Answer to question 6: the resolve path already took the rider first; **no code change was needed**.
* New concurrent test: a deposit and a resolve for the same rider at once, with a timeout that would catch a hang.
  Result over 20 runs: **20 / 20** (after a test fix: it never consumed the second delivery's event).

### 8. Maker-checker adjustments (question 7)
* CASH (a correction after the deposit's POS shift closed: the closed drawer and its Z-report are never touched; an
  open shift's entry -> 409, reverse it instead) or EARNINGS (a mispriced delivery, a bonus, a granted failed
  attempt).
* **Requester != approver, and neither is the rider, in the DATABASE:** CHECK `four_eyes`
  (`decided_by <> requested_by`) and CHECK `not_the_rider` (`rider_admin_user_id` is copied onto the row), as well
  as the API's 403.
  * A CHECK, not a trigger: it cannot be bypassed by `session_replication_role = replica` and has no code to get
    wrong.
  * Tested as the app role.
* **Decided once:** approve / reject lock the row, compare `version` (409 STALE_VERSION) and refuse a decided row
  (409 ADJUSTMENT_NOT_PENDING). Approval writes exactly one ledger row (UNIQUE `adjustment_id` in each ledger).
* **Idempotency-Key** (required) on request, approve and reject.
  * Staff keys in `idempotency_keys`, scope `rider_pay`: the subject is the rider for a request, the adjustment for
    a decision.
  * The same key and the same body replay the first answer and write nothing (no audit row either). The same key
    with another body -> 409 IDEMPOTENCY_KEY_REUSED. A NEW key on a decided adjustment -> 409: it is never
    decided twice.
  * A decision's key is looked up after the row lock, so same-key taps take turns.
* **Expiry:** `expires_at` = request time + `RIDER_ADJUSTMENT_EXPIRY_DAYS` (7), fixed on the row so a policy change
  never moves existing requests. Deciding after it -> 409 RIDER_ADJUSTMENT_EXPIRED, even before the hourly
  `delivery.adjustments_expire` job marks the row EXPIRED. The job uses SKIP LOCKED: a request being decided right
  now is left alone.
* **Large amounts:** |amount| > `RIDER_ADJUSTMENT_LARGE_PAISE` (Rs 2,000) also needs
  `rider_pay:adjust_approve_large` (ADMIN, ACCOUNTANT: head office, not an outlet manager) -> 403
  RIDER_ADJUSTMENT_LARGE. A typo guard caps any adjustment at `RIDER_ADJUSTMENT_MAX_PAISE`.
* Answer to question 7: four eyes in the DB and "decided once" were already in place; **expiry, the large-amount
  permission and the Idempotency-Key were added.**

### 9. Permissions
| Permission | Roles |
|---|---|
| `rider_pay:read` | ADMIN, OUTLET_MANAGER, DELIVERY_MANAGER, ACCOUNTANT |
| `rider_pay:manage` (publish a card) | ADMIN, OUTLET_MANAGER |
| `rider_pay:adjust_request` | ADMIN, OUTLET_MANAGER, DELIVERY_MANAGER |
| `rider_pay:adjust_approve` | ADMIN, OUTLET_MANAGER, ACCOUNTANT |
| `rider_pay:adjust_approve_large` | ADMIN, ACCOUNTANT |
| `rider_cash:review` (resolve a variance) | ADMIN, OUTLET_MANAGER, ACCOUNTANT |

A rider holds none (`rider:self` reaches only `GET /rider/earnings`); a cashier counts cash and never decides on it.

### 10. Tool versions (question 8)
* ruff, mypy, pytest, pytest-asyncio, pytest-timeout and hypothesis are **pinned exactly** in `pyproject.toml` (they
  judge the code); `uv.lock` already pinned everything and CI installs with `uv sync --frozen`.
* The pin also stops `uv lock --upgrade` from silently changing a verdict.
* The `alembic/env.py` typing fix (mypy 2.3.1 flagged `include_object`; behaviour unchanged) is unrelated to this
  phase.

## Consequences
* A delivery's pay appears a few seconds after it finishes (the consumer), or when a card is published (waiting).
* No customer data reaches the pay path: events and responses carry ids and amounts; the attempt proof stores a
  distance, not a position.
* The verifier reads everything (full scans): off-peak, or a replica.

## Measured (2026-11-30, from the real runs)
| What | Value |
|---|---|
| `GET /rider/earnings` statements | 4 (the rider's own; a manager's read of a rider: 4) |
| `POST .../resolve` (DEDUCT) statements | 11-13 (with / without the Idempotency-Key row and the audit row) |
| `POST .../rider-adjustments/{a}/approve` statements | 13-14; a replayed key: 3 |
| consumer write, statements per earning | **10** in its transaction: dedupe SELECT + INSERT, the delivery, the rate-card advisory lock (SHARED), the card, the rider lock, the existence check, the balance UPDATE, the ledger INSERT, the outbox INSERT (the estimate "6 + the outbox row" left out the dedupe pair and the lock) |
| deliver / fail statement counts | deliver (COD) **15**, fail 14: unchanged from 9c-1 (the facts ride the finishing UPDATE) |
| EXPLAIN: review queue on seeded volume | **30.9 ms** for 20,001 variances at one outlet (40 open): it reads them all (`docs/explain/phase9c2_pay.md`); open item below |
| EXPLAIN: earnings read on seeded volume | 0.16 ms (today / week) + 0.05 ms (newest 50), ix_rider_earnings_ledger_rider, 235,170 rows |
| Postgres parity, 400 + 7 cases | passed |
| integration (flow 15, db guards 5, parity 1) | 21 / 21 (after the fixes below) |
| concurrency file, 20 runs in a row | 6 tests x 20 runs: 20 / 20 |
| migration 0046 up / down / up | clean; after the downgrade the schema is identical to a fresh 0045 and the seeded rows are equal (ids aside); `alembic check` at head (0048): no drift |
| mutation checks | variance-row lock removed: caught (`test_two_simultaneous_resolutions...`); UNIQUE (delivery_id, kind) removed: caught; CHECK earnings >= 0 removed: **survived** at first (the app checks first, no test reached the CHECK) -> new guard test `test_a_riders_pay_figures_never_go_below_zero`, now caught |
| the consumer through real Kafka | `test_rider_earnings_kafka.py`: a waiting delivery priced by a back-dated first card, a redelivery = DUPLICATE (one EARNING), `kill -9` after the EARNING committed and before the offset commit = DUPLICATE on redelivery, paid once; 3 / 3 runs |

### Found by the verification (2026-11-30)
* **A bug: every adjustment request answered 500.** `adjustment_data` serialised the row with orjson, and after
  `session.refresh` the ids are asyncpg's own UUID class, which orjson refuses. Fixed with `default=str` (as
  `audit/decorator.py`); the same pattern in 9c-2b-1's `payouts._native` was fixed with it.
* Test-only fixes: the distance check compared the geodesic with the helper's flat-earth 4 km (111,320 m per degree
  of latitude is 0.6 % long at 13 N: 3,975 m); a raw jsonb read as text; an untyped `ST_Project` parameter; two
  riders at the same 100 m (a tie); the pay invariant's row comparison against a multi-column subquery (written in
  9c-2b-2); a concurrency test that never consumed its second delivery.

## Open items
* **The review queue reads the outlet's whole variance history** (31 ms at 20,000 variances, about ten years of one
  outlet). Fix when it matters: a mutable open-variances table (a row per open variance, deleted when it closes, as
  rider_earnings_pending) or a bounded review window.
* HR / legal: whether deducting a cash shortfall from earnings is allowed, and the cap (50 % placeholder).
* CA: the accounting treatment of a waived shortfall and of a deduction.
* Ops: failed-attempt pay for VEHICLE_BREAKDOWN; stronger attempt proof (call log; a photo exists since 9c-3, ADR 0047,
  but pay does not read it: using it would need a person to review it).
* 9c-2b: payouts (the period reset), a mock bank adapter, bank reference + last 4 digits only. 9c-2b-1 (payout
  accounts, batches, numbered pay periods) is ADR 0045; the bank, 9c-2b-2, is ADR 0046 (both accepted 2026-12-01).
