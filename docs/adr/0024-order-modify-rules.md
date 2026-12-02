# 0024. Order modify while PENDING: price lock, post-redemption coupon mode, derived refund due

* Status: Accepted · Date: 2026-10-25 · Phase 5c (refund execution: Phase 6; outlet accept / reject: Phase 7)
* Code:
  * `app/modules/orders/`:
    * `changes.py` (OrderChangeService: preview / modify / cancel)
    * `repricing.py` (the price lock)
    * `states.py` (OrderStateMachine)
    * `money.py` (refund due)
    * `maintenance.py` (verifier)
  * `app/modules/coupons/engine.py` (`EvaluationMode.POST_REDEMPTION`), `coupons/redemption.py` (`adjust`, release
    reasons)
  * `app/modules/checkout/stock.py` (`StockPort.replace`), migrations `0022` / `0023`
* Tests:
  * `tests/integration/test_order_changes.py` (22)
  * `test_order_concurrency.py` (7)
  * `test_order_crash.py` (SIGKILL before / after COMMIT)
  * `test_order_queries.py`
  * `tests/unit/test_order_units.py`

## Context
A customer may change an order until the outlet accepts it (SPEC: "modify order only while PENDING; re-price,
revalidate stock + coupon, revision history; cancel + refund"). This raises three questions that have no technical
answer, only a product answer the code must apply consistently:
1. Which price applies to an order that was already priced?
2. What happens to a coupon that applied at placement but not to the changed order?
3. What does a paid order owe back, and how does that stay right after several changes?

## Decision

### 1. The price lock (a PRODUCT POLICY)
* A line whose **variant AND quantity are unchanged** keeps its **sold** unit price, tax rate, HSN, name and label
  (from `order_items`). A **new line, or a line whose quantity changed, is priced whole at today's catalog price**.
* The **rounding strategy recorded on the order** is reused. The `coupon.rounding_v2` flag is **never** re-evaluated
  during a modify.
* The **delivery fee** (and the zone minimum) stay as placed while the destination is still in the zone that priced
  them. The zone is recorded on the order at placement (`delivery_zone_id`, `zone_fee_paise`,
  `zone_min_order_paise`). Another zone, or no zone, prices it again. The **place of supply** follows the address.
  The packaging fee stays as placed.
* **Availability is re-checked for every line**, because the order is fulfilled from now. An unavailable untouched
  line blocks the modify with the line flagged (`UNAVAILABLE_ITEM` with its variant id). The outlet's opening hours
  are not re-checked: the order is already in its queue.
* The repricer **builds the snapshot with the locked values**, and the SAME pure `PricingEngine` prices it. The
  engine has no "modify mode", and `pricing_hash` covers the locked prices, so the preview's hash is the
  modify's hash.

**Why this policy.** It is what a customer expects at a counter: "you kept the biryani, it costs what it cost; the
extra cola costs today's price". The alternatives each fail someone:
* **Re-price everything at today's price:** a price rise between placement and modify silently raises the untouched
  part of the order, and a customer adding a cola would see the whole order go up.
* **Lock everything at placement prices, including new lines:** creates an arbitrage (place a tiny order before a
  price rise, then modify it into a big one).
* **Lock by variant only, ignoring quantity:** "+1 biryani" would be sold at the old price for both units. Pricing a
  changed line whole keeps one price per line, so one line of the invoice never has two unit prices.

### 2. Coupons: a post-redemption evaluation mode
The order's coupon use is already **REDEEMED** and counts against the total and per-user limits. The coupon may
also have expired or been deactivated since placement. Re-running the checkout chain would therefore refuse it for
reasons that have nothing to do with the change: "limit reached" because of its own use, "inactive", "first order
only" because the order itself is now a prior order.

`CouponEngine(mode=EvaluationMode.POST_REDEMPTION)` runs the **same engine** with a named subset of the chain:
* **Kept (cart-dependent):** outlet, minimum order, scope / eligible items. The strategies re-apply BOGO pairing
  and the max-discount cap.
* **Skipped:** active status, validity window, allowlist, total limit, per-user limit, first-order-only.

Unit-tested both ways for every skipped rule, and integration-tested: a coupon deactivated and expired after
placement, with its only total and per-user use being this order's, still applies.

Outcomes:

| Outcome | What happens |
|---|---|
| Same discount | Nothing to write on the coupon |
| Different discount | `CouponRedemptionService.adjust` updates the REDEEMED use's amounts **in place**, under the coupon row lock. Counters unchanged (it is the same one use). The old amount is in the revision. |
| No longer applies | 409 `COUPON_NO_LONGER_APPLIES` with **both** prices: `data.current` (the order now) and `data.after_dropping_coupon` (breakdown + its `pricing_hash`). The client resubmits with `drop_coupon=true` and that hash. The preview shows the same as `without_coupon`. |
| Dropped | REDEEMED -> **RELEASED** (`COUPON_DROPPED`) under the coupon row lock; `redeemed_count` decremented; `verify_coupon_counters` shows no drift (tested). |

### 3. Refund due is DERIVED, never accumulated
* `refund_due_paise = max(captured - new payable, 0) - refunds already issued` after a modify.
* `captured - refunds already issued` after a cancel.
* Recomputed **under the order row lock** on every modify and cancel (`orders.money`), so repeated modifies cannot
  double count. A property test drives random sequences of payables: only the last state matters.
* Stored on `orders`, in the CHECK `refund_bounds`, and emitted in `OrderModified` / `OrderCancelled`.
* A partial index `ix_orders_refund_due` (WHERE refund_due_paise > 0) is Phase 6's queue. Phase 6 issues refunds
  idempotently keyed by `(order_id, revision)` and raises `refunds_issued_paise`.
* **Paid ONLINE orders:**
  * The new payable must be `<= captured - refunds issued`. Otherwise 409 `ORDER_TOTAL_INCREASE`, and the message
    says to cancel and reorder.
  * Collecting a top-up payment is out of scope.
* **COD:** any new total, subject to `COD_MAX_ORDER_PAISE`, the same rule checkout now applies (`CodWithinLimit`).

### 4. Window, limits, guards
The guards run in this order, each refusing with its own code:

| Guard | Rule | Refusal |
|---|---|---|
| Status | `OrderState.can_customer_modify`, True only for PENDING | 409 `ORDER_NOT_MODIFIABLE` |
| Version | `expected_order_version` must be the current version | 409 `STALE_VERSION` |
| Window | `ORDER_MODIFY_WINDOW_S` (300 s), measured from **`pending_at`** (entering PENDING: COD at placement, ONLINE at the capture). Never from `placed_at`, or a slow payment would eat the window. Compared with the **DB clock read in the statement that locks the row**. | 409 `ORDER_MODIFY_WINDOW_CLOSED` |
| Count | `ORDER_MAX_MODIFICATIONS` (5) bounds revision growth | 409 `ORDER_MODIFY_LIMIT_REACHED` |

* **Cancel is not bound by the window:** it is allowed whenever the order is PENDING.
* `GET /orders/{id}` returns `modifiable_until`.
* The id of an order whose payment is still pending (only the saga knows it) answers 409, not 404.
* **A body equal to the order** returns it as is: no revision, no version bump, no event.
* The body is the **full desired state** (replace semantics): lines `[{variant_id, qty}]` in order + `address_id`.
* `expected_pricing_hash` comes from `POST /orders/{id}/modify-preview` (same body, writes nothing, no key,
  rate-limited in its own route group).

### 5. One transaction, one lock order, one key
* There is no saga: every participant is in this database.
* **Lock order:** order row (`FOR UPDATE` + DB clock) -> stock (`StockPort.replace`, one call with both sides;
  Phase 8 locks stock rows in variant-id order) -> coupon row **last**.
* The order row is written by the ORM's version check (`UPDATE ... WHERE version = seen`), a compare-and-set.
  Status changes go through `OrderStateMachine.transition` (compare-and-set on status AND version), the ONLY
  writer of `orders.status` after placement (architecture test).
* **Idempotency-Key** (required on modify and cancel):
  * The key row is born COMPLETED with the answer, in the same transaction.
  * Scope `order` for every order mutation. The request hash covers the **operation and the order id**, so the same
    key reused on another body, operation or order is 409 `IDEMPOTENCY_KEY_REUSED`.
  * **Deviation from the brief (G6):** scope is `order`, not "operation + order id". With the operation and the
    order inside the scope, a reused key would land in a different row and silently start a fresh operation instead
    of answering 409. The uniqueness `(customer_id, scope, key)` and the new migration are as asked.

## Consequences
* **Phase 6:** refunds consume `refund_due_paise` (queue index, events, idempotency `(order_id, revision)`) and
  raise `refunds_issued_paise`. The formula stays.
* **Phase 7:**
  * An outlet accepts through `OrderStateMachine.transition(PENDING -> CONFIRMED)`. The modify-vs-confirm race is
    already tested: the compare-and-set means a modify never lands on a confirmed order.
  * An admin edit is the same service with actor ADMIN.
* **Phase 8:** implements `StockPort.replace`. A failure already rolls the whole modify back (tested with a fake).
* **Cost:**
  * modify: 15 statements (22 with a coupon);
  * cancel: 11 (18 with a coupon);
  * preview: 4 (6 with a coupon), for any number of lines.
* **Found on the way:**
  * The placement updated each new order a second time (to set `event_version`), leaving every order at version 2.
    It now decides it before the INSERT: checkout costs 31 / 49 statements (was 32 / 50).
