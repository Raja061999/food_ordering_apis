# 0011. Checkout saga: orchestration, one step per transaction, resumable

* Status: Accepted · Date: 2026-10-23 · Phase 5b-1 (payment steps: 5b-2)
* Code:
  * `app/modules/checkout/`: `saga.py` (runner), `states.py` (State classes), `facade.py`, `validation.py`,
    `idempotency.py`, `stock.py`, `recovery.py`
  * `app/common/static_data/checkout.py` (states and transition table)
  * migration `0019`
* Tests:
  * `tests/integration/test_checkout_saga.py`:
    * failure injection before and after EVERY step's commit, resumed by a same-key retry AND by the recovery job;
    * compensation with crashes inside it;
    * deadlines;
    * the 50-buyer coupon race;
    * double submit, with Redis up and down.
  * `tests/integration/test_checkout.py`, `tests/unit/test_checkout_units.py`

## Context
Placing an order touches state owned by different modules: the cart, coupon uses (ADR 0013), stock (Phase 8) and,
from 5b-2, a payment held by a gateway outside our database. A single database transaction cannot hold a
gateway's payment. Even inside Postgres, one long transaction would hold the coupon row lock while a gateway call
runs. So checkout is a **saga**: a sequence of local steps, each with a compensation, that ends in exactly one of two
outcomes:
* an order, with every hold converted;
* no order, with every hold released.

The choice is between **orchestration** (one coordinator tells each participant what to do) and **choreography**
(each participant reacts to the previous one's event).

## Decision

### 1. Orchestration
`CheckoutSagaRunner` is the coordinator. The saga's state lives in one row (`checkout_sagas`), and the steps are
State classes:

    PRICED -> STOCK_RESERVED -> COUPON_RESERVED -> ORDER_PLACED -> COMPLETED
         \___________\________________\_____> COMPENSATING -> FAILED

The allowed edges live in ONE table, `SAGA_TRANSITIONS`. The runner refuses any other edge
(`IllegalSagaTransitionError`), and a unit test checks that every live state has exactly one handler.

### 2. One step = one transaction, state written with the effect
Each step runs in this order:
1. Open a transaction and `SET LOCAL lock_timeout`.
2. Lock the saga row `FOR UPDATE`. This is the per-saga serialization point: two runners never run the same step.
3. Do the step's work.
4. Write the new state.
5. COMMIT. The work and the state are committed together.

What a crash does:

| Crash | Effect | Next run |
|---|---|---|
| Before COMMIT | Loses both the work and the state | Redoes the step |
| After COMMIT | Loses nothing | Starts from the new state |

Steps are idempotent:
* Coupon and stock holds use the key `checkout:<saga id>`, so a retried reserve returns the SAME hold.
* The order id is decided at pricing and stored in the snapshot.
* `orders.checkout_saga_id` is UNIQUE.
* A step runs only while the row is in its state.

### 3. Resumable from three places
`run(saga_id)` advances a saga from wherever it is. It is called by:
* the request that started it;
* a retry with the same `Idempotency-Key` (ADR 0021). The request answers 503 + `Retry-After` when a step failed,
  and the retry resumes;
* the recovery job `checkout.resume_sagas` (every minute, single runner via the 4b job lock). It picks LIVE sagas
  untouched for `CHECKOUT_STEP_STUCK_S`.

Two runners on one saga are harmless: the second waits on the row lock, then finds the step done.

### 4. Compensation and the point of no return
* **Before ORDER_PLACED:** a business failure (`SagaAbort`: coupon limit reached, coupon invalid or expired, cart
  changed, out of stock) or a passed deadline (`CHECKOUT_SAGA_DEADLINE_S`, default 10 min) moves the saga to
  COMPENSATING. That step releases the coupon use and the stock hold (both idempotent), stores the failure as the
  key's answer, and ends in FAILED.
* **ORDER_PLACED is the point of no return:** the order exists, so recovery only completes it. Undoing an order is a
  cancellation (5c), with its own rules and refund.

### 5. Transient errors are retried in place, but must never hide a bug
A step that failed on a transient database condition is retried up to 3 times with jittered backoff. The conditions:
* a lock wait on a hot coupon row (`lock_not_available`, `COUPON_BUSY`);
* a deadlock victim;
* a serialization failure.

Each retry is logged with its reason (`checkout.saga_step_retry`). The coupon-race test asserts there are **zero**
deadlock retries. A deadlock is a lock-order bug, and one was found (story 19) that retries had masked.

### 6. Placement is ONE transaction
The COUPON_RESERVED step does all of the following in one transaction:
* Lock the cart (it must still be ACTIVE and at the version it was priced at, else CART_CHANGED).
* Redeem the COD coupon.
* Insert the order, its lines and the first status-log row.
* Mark the cart CHECKED_OUT.
* Write `OrderPlaced` to the outbox (ADR 0009).

**Lock order:** saga → cart → coupon (`FOR UPDATE` before any insert whose FK points at the coupon) → order rows.

## Why orchestration (alternatives)
* **Choreography** (cart publishes CheckoutRequested, coupons reacts, then stock, then orders): rejected for checkout.
  * The flow would be spread over several consumers.
  * "Where is my checkout?" would need a reconstruction from events.
  * Compensation order would be implicit.
  * Every step would add a broker round trip to the customer's wait.
  * Choreography stays the right tool AFTER the order exists: KOT, notifications and reports react to `OrderPlaced`
    (Phase 7+).
* **One big transaction:** impossible once a gateway is involved (5b-2), and it would hold the hot coupon row lock
  for the whole checkout.
* **Two-phase commit across services:** no participant here supports XA. It also blocks on coordinator failure.
* **Temporal / Step Functions as the orchestrator:** a new piece of infrastructure for one flow. The saga table,
  the 4b scheduler and Postgres row locks give the same guarantees for this scale.

## Consequences
* 5b-2 adds `PAYMENT_PENDING` between COUPON_RESERVED and ORDER_PLACED:
  * a handler creates the payment intent (idempotency key = saga id);
  * a `payments.events` consumer moves the saga on;
  * a payment timeout compensates (void the intent and release the holds).
* Phase 8 swaps `NoStockTracking` for real inventory; the saga does not change.
* The cost of crash safety is statements: 32 per checkout without a coupon and 50 with one, fixed for any number of
  lines (pinned by `test_checkout_queries.py`). Since 5c: 31 / 49 (the placement no longer UPDATEs the new order to
  set `event_version`; it is decided before the INSERT).
* Undoing a placed order is a cancel (5c, ADR 0024), through `OrderStateMachine`, never a compensation.

## Addendum (2026-10-24, Phase 5b-2): payment states
The forward path for ONLINE checkouts:

    ... COUPON_RESERVED -> PAYMENT_PENDING -> PAYMENT_CAPTURED -> ORDER_PLACED -> COMPLETED

* **COUPON_RESERVED (ONLINE)** creates the payment intent (provider key = saga id) and commits PAYMENT_PENDING. COD
  still places the order directly.
* **PAYMENT_PENDING is PARKED** (`PARKED_SAGA_STATES`).
  * No runner step leaves it: the payments consumer does (capture -> PAYMENT_CAPTURED, failure -> COMPENSATING), or
    the recovery job once the payment expires (it reconciles with the provider first).
  * The generic step deadline does not apply to it (`DEADLINE_SAGA_STATES`).
* **PAYMENT_CAPTURED is forward-only, like ORDER_PLACED:** the money is taken, so the placement runs (retried until it
  succeeds) and never aborts on a cart change.
* **COMPENSATING** also voids an open intent. If the provider answers CAPTURED, the money is kept and flagged
  `needs_refund` (ADR 0022: capture wins).
* **One live checkout per customer** (partial UNIQUE index), because an ONLINE saga lives minutes.
* The runner treats "provider unavailable" during compensation as transient (retried until the void is confirmed).
  At intent creation it compensates instead (PAYMENT_GATEWAY_UNAVAILABLE, nothing charged).
* **Bug found:** `checkout_sagas.failure` was varchar(24), and `PAYMENT_GATEWAY_UNAVAILABLE` has 27 characters.
  Migration 0021 widens it (metadata-only), and a unit test now checks every enum value against its column length.
