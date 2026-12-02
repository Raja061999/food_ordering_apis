# 0013. Coupons: integer money, BOGO pairing, reserve / redeem / release under one row lock

* Status: Accepted · Date: 2026-10-17 · Phase 3c-1
* Code: `app/modules/coupons/engine.py` (pure engine), `redemption.py` (reserve / redeem / release),
  `validation.py` (customer validate), `maintenance.py` + `scripts/verify_coupon_counters.py` /
  `scripts/release_expired_coupons.py`, migration `0013`
* Tests: `tests/unit/test_coupon_engine.py` (Hypothesis), `tests/integration/test_coupon_concurrency.py`,
  `tests/integration/test_coupons.py`, `tests/integration/test_migration_coupon_permissions.py`

## Context
A coupon is money and a scarce resource. Three things must hold:

1. Amounts are exact and reproducible: the same cart and coupon always give the same paise, the parts always add up,
   and a later engine change never alters an amount a customer was already charged.
2. A limited coupon is never oversold, even when hundreds of checkouts race for its last uses, and a use held by an
   abandoned checkout comes back.
3. The validate endpoint does not tell an attacker which codes exist.

Checkout (Phase 5) is a saga: reserve the coupon, take payment (up to `PAYMENT_TIMEOUT_S`), then redeem, or release
it as compensation.

## Decision

### 1. Money: integer paise, basis points, round once
* Percentages are integer **basis points** (`percent_bps` 1..10000) and amounts are integer paise. The API fields are
  `StrictInt`: `1000.0`, `10.5` and `"1000"` are all rejected with 422. DB CHECKs enforce the values per type:
  PERCENT 1..10000 bps (no flat amount), FLAT > 0 paise (no bps), FREE_DELIVERY / BOGO neither.
* `discount = (base_paise * bps + 5000) // 10000` (half-up, `HalfUpRounding`), rounded **once per coupon**, then
  capped by `max_discount_paise` and by the eligible base.
* The result has two parts, `item_discount_paise` and `delivery_discount_paise`. The item part is split over the cart
  lines by **largest remainder**, so the line amounts always add up exactly and no line goes negative or above what
  is left on it (Hypothesis checks this for up to 3 stacked coupons).
* Every redemption stores `engine_version` (`coupon-engine/1`) and `rounding_strategy` (`half_up`).

| Cart | Coupon | Result |
|---|---|---|
| 1 x 19900 + 1 x 34900 = 54800 | 12.5 % (1250 bps) | 6850 exactly; lines 2488 + 4362 (the leftover paisa goes to the lower line_no) |
| 2 x 34900 = 69800 | 20 %, cap 10000 | 13960, capped to 10000 |
| 1 x 1001 | 33.33 % (3333 bps) | 333.63 -> **334** (half-up, once) |

### 2. BOGO: pair by price, the cheaper unit of each pair is free
The eligible units are sorted by unit price, highest first. Ties are broken by variant id, then line order, so the
result is deterministic. Units are paired as 1st+2nd, 3rd+4th and so on; the **second (cheaper or equal) unit of each
pair is free**, and an odd unit left at the end pays full price. `max_discount_paise` caps the total.

| Units (paise) | Pairs | Free |
|---|---|---|
| 3 x 300, 1 x 100 | (300, 300) (300, 100) | 300 + 100 = **400** |
| 1 x 34900, 2 x 19900 | (34900, 19900), 19900 pays | **19900** |
| three different variants at 250 | sorted by variant id; the leftover pays | **250** (attributed to the 2nd unit's line) |
| 2 x 50000, cap 20000 | (50000, 50000) | 50000, capped to **20000** |

Customers get the most generous outcome that is still predictable: the cheaper item of each pair is free. The
alternative, making the cheapest items free, gives away more when items are paired across very different prices.

### 3. Validate: uniform where it matters, identical work on every path
* The eligibility Chain of Responsibility checks in this order: active -> allowlist -> outlet -> validity window ->
  min order -> scope -> total limit -> per-user limit -> first order. The first group (unknown, INACTIVE,
  NOT_ALLOWLISTED, WRONG_OUTLET, NOT_YET_VALID) always answers `COUPON_INVALID` with the same message and no detail.
  Specific reasons (EXPIRED, MIN_ORDER with `shortfall_paise`, NO_ELIGIBLE_ITEMS, USAGE_LIMIT_REACHED,
  PER_USER_LIMIT, FIRST_ORDER_ONLY) are only shown once the coupon is really available to this customer.
* Every outcome is **HTTP 200 with the same shape**.
* **A fixed pipeline of 5 statements** on every path: (1) the outlet together with the DB clock, (2) the priced cart
  lines, (3) the category ancestry, (4) the coupon fetch (rows with their scopes aggregated in; the usage counters
  are columns of the same row), and (5) customer usage (allowlist and active uses, run against the nil UUID when no
  code matched). A delivery location adds one zone lookup on every path. This is the **blocking test**: identical
  query counts for unknown / inactive / wrong outlet / not yet valid / expired / min order / no eligible items /
  limit reached / valid. A latency check runs nightly and is non-blocking (median of 300 interleaved runs each:
  5.9 / 6.1 / 6.3 ms for valid / inactive / unknown).
* Failed CODE attempts (uniform reasons and the code-specific limits) are throttled: more than 10 in 10 minutes, per
  customer or per IP, gives 429 `COUPON_VALIDATION_LOCKED` for this endpoint only. Cart failures (min order,
  scope, stacking) do not count. Failures go to the security log with the code masked (`SU***`).
* Server-generated codes are 10 characters from a 25-symbol alphabet with no look-alike characters. Vanity codes
  shorter than 8 characters are accepted with a warning.

### 4. Stacking
Coupons are applied in priority order (ties broken by `created_at`, then `id`), at most `COUPON_MAX_PER_CART`
(default 3). Each coupon works on what is **left** on each line after the earlier ones, so the item part is capped
by the eligible item subtotal and the delivery part by the delivery fee. If the first coupon to apply is
non-stackable, it applies alone. That can be less generous than the best possible combination. This is intentional:
the result is predictable, and admins control it through `priority`.

### 5. Reserve / redeem / release: one row lock, O(1) counters
* `coupons.reserved_count` and `coupons.redeemed_count` are changed **only while holding the coupon row lock**
  (`SELECT ... FOR UPDATE`), in the same transaction as the `coupon_redemptions` row. The limit check reads those
  counters on the locked row: it costs O(1), with no `COUNT(*)` per checkout.
* The counters change through SQL `UPDATE ... SET n = n + k`, not the ORM, so checkouts do not bump the coupon's
  optimistic `version`, and an admin editing a busy coupon is not made stale by every checkout.
* **Bounded wait:** `SET LOCAL lock_timeout = COUPON_LOCK_TIMEOUT_MS` (default 2000) only for that transaction.
  SQLSTATE 55P03 maps to 503 `COUPON_BUSY` with `Retry-After: 1` and nothing written, which is safe to retry.
  Because it is `SET LOCAL`, the pooled connection goes back to the role default afterwards (tested).
* **Idempotency:** `(coupon_id, idempotency_key)` is unique. The key is checked before the lock (cheap replay) and
  again after it (a duplicate that waited on the lock finds the winner's row). A key reused by another customer
  gives 409.
* **Expiry uses the database clock:** `expires_at = now() + COUPON_RESERVATION_TTL_S`. Config validation
  enforces TTL >= `PAYMENT_TIMEOUT_S` + 120 s, so a hold outlives a slow payment. Expired holds are released
  **lazily** under the same lock by the next reserve or redeem of that coupon (partial index
  `(coupon_id, expires_at) WHERE state = 'RESERVED'`), and by `coupons.release_expired` (scheduler job every 5 min; also `scripts/release_expired_coupons.py`; one short
  transaction per coupon).
* **Redeem** RESERVED -> REDEEMED is idempotent. **Release** (compensation) is idempotent and also returns a REDEEMED
  use (refund). Redeem after a compensation release gives 409 `COUPON_REDEMPTION_STATE`.
* **Redeem of an expired hold** (the payment was slower than the TTL): the use is re-acquired atomically under the
  lock. **If the limit is full by then, the paid order is honoured**: the redemption is recorded with
  `over_limit = true`, `coupon_over_limit_redemptions_total` is incremented and a WARN is logged. The customer was
  shown and charged the discounted price, so refusing would mean a support case or a surprise charge. The cost is at
  most a few uses over the limit, visible in the usage report (`any_over_limit`). Only an explicit compensation
  release refuses a redeem.
* **Drift check:** `scripts/verify_coupon_counters.py` recounts from `coupon_redemptions` and exits 1 when the
  counters differ; `--fix` rewrites them under the same row lock checkout uses.

### 6. Permissions
`coupon:manage` becomes `coupon:create` / `read` / `update` / `delete` (migration 0013):
* Every role or override that held manage gets all four. A DENY on manage becomes a DENY on all four, and DENY wins
  over an existing ALLOW.
* The migration is idempotent and audited (`rbac.permission.renamed`, by actor `system`). The audit entry also
  records an **undo log**: the `coupon:read` grants it created or escalated.
* The downgrade restores manage wherever a write permission is held, then reverses exactly that undo log. Without
  it, a DENY on manage would come back as an extra DENY on read and silently remove read access. A test found this.
* The deploy step after migrations (`scripts/seed_rbac.py` -> `sync_and_invalidate`) bumps the global
  permission-cache version, so no API process keeps serving a pre-migration permission set.
* Outlet scoping: a coupon with `outlet_id = X` needs a grant that covers X. A global coupon needs a global grant.
  If the caller cannot read the coupon's outlet the answer is 404; if they can read it but lack the write
  permission, 403.

## Consequences
* Proven by tests on real Postgres, each scenario followed by a counter recount:
  * 50 distinct buyers against a limit of 10 -> exactly 10.
  * 50 attempts by one customer against a per-user limit of 2 -> exactly 2.
  * 20 replays of the same key -> one row.
  * 20 repeated runs, all green.
* Mutation check: without `FOR UPDATE` all 50 buyers got the coupon (`{'reserved': 50}`), and the tests fail.
* **Hot-row bottleneck:** every checkout using one coupon serializes on its row. Each critical section is
  short (estimated ~1–3 ms, not yet benchmarked), so a single coupon tops out around a few hundred reservations per
  second; beyond that, waiters hit the lock
  timeout and get `COUPON_BUSY`. Sharding the counter is described in `docs/design/04-scaling-plan.md`.
* `over_limit` redemptions can exceed `total_usage_limit` by a few uses. This is visible and counted.
* `FIRST_ORDER_ONLY` always passes until Phase 5 provides order history (`NoOrderHistory`). This is an open item in
  PROGRESS.

## Alternatives
* **`SERIALIZABLE` with retries:** correct, but many conflicting checkouts on one coupon cause retry storms. An
  explicit row lock with a bounded wait behaves predictably under contention.
* **`UPDATE coupons SET reserved_count = reserved_count + 1 WHERE reserved + redeemed < limit` without a lock:**
  atomic for the total limit, but it cannot also enforce per-user limits, idempotency and lazy expiry in one step.
  The row lock covers all of them.
* **A Redis counter (`DECR`):** fast, but it is a second source of truth that must be reconciled with Postgres, and
  it loses state on failover. Rejected; Postgres is the system of record.
* **`COUNT(*)` over redemptions per check:** O(n) under the lock, which grows with popularity. Rejected in favour of
  stored counters plus the verifier.
* **Refusing a paid order whose hold expired:** strictly enforces the limit, but at the customer's expense.
  Rejected (section 5).

## Addendum (Phase 5a-1): a coupon on the cart
* **Reference only:** the cart stores ONE coupon reference (`carts.applied_coupon_id`). The engine's multi-coupon
  stacking is NOT exposed through the cart yet; a successful apply replaces the attached coupon.
* **Strict at attach, lenient later:** `PUT /cart/coupon` attaches only a coupon that applies NOW. Evaluation and
  attach run in ONE transaction holding the cart row FOR UPDATE, so a concurrent item change cannot slip between the
  check and the attach (tested in both orders of the race). A success bumps the cart version; re-applying the
  attached coupon is a no-op; a rejection leaves the attached coupon untouched. Later re-evaluation (5a-2 pricing)
  is lenient: the coupon stays attached and is reported `applicable: false` with a (masked) reason.
* **Advisory:** attach reserves nothing. Checkout's reserve (5b) is authoritative, and its limits can still refuse.
* **One oracle, not two:** the same validate pipeline, the same `public_rejection` masking and the same failure
  throttle. Only CODE failures count; cart reasons (`MIN_ORDER` with `shortfall_paise`, `NO_ELIGIBLE_ITEMS`) are
  specific and do not count. Guests get a fixed 401 `LOGIN_REQUIRED` before any lookup: 0 queries, no throttle
  counter, identical for real and unknown codes.
* **Identity:** per-user limits and the first-order rule also count the deleted accounts linked to the customer's
  phone / email (ADR 0020).
