# 0022. Payments inside checkout: a PaymentGateway port, a mock provider, capture wins

* Status: Accepted · Date: 2026-10-24 · Phase 5b-2 (real providers, signed webhooks, refunds, wallet: Phase 6)
* Code:
  * `app/modules/payments/`: `gateway.py` (port, MockGateway, GuardedGateway), `dependencies.py` (one gateway per
    process), `service.py` (notification, outcome, reconciliation), `consumer.py`, `events.py`, `dev_router.py`,
    `models.py`
  * `app/modules/checkout/states.py` (intent creation, paid placement, void on compensation),
    `checkout/recovery.py` (payment reconciliation)
  * `workers/payments_worker.py`, migration `0021`
* Tests:
  * `tests/integration/test_checkout_online.py`: pay, decline, reorder / duplicate events, timeout with and without
    a late notification, provider down and the breaker opening, one live checkout per customer;
  * `test_checkout_saga.py` (online crash matrix);
  * `test_checkout_trace.py` (one trace through Kafka);
  * `test_checkout_queries.py`.

## Context
SPEC's saga is: reserve stock -> price -> **create payment -> await payment event** -> confirm, with compensations.
Phase 6 owns the providers. Checkout cannot wait for Phase 6 to be correct about money, though: what happens when the
payment succeeds after we gave up, when the notification is lost, or when the provider is down. 5b-2 builds those
rules against a provider that behaves like a real one.

## Decision

### 1. A port with three calls, the mock behind it
`PaymentGateway`:
* `create_intent(key, amount)`: idempotent on the key, which is `checkout:<saga id>`.
* `status(ref)`.
* `void(ref)`: returns the RESULTING status. CAPTURED means it was too late.

**`MockGateway` is "the outside world":**
* its own ledger (`mock_gateway_payments`) and its own transactions, which never roll back with ours;
* its own idempotency (UNIQUE idempotency_key);
* an outage / latency switch (`mock_gateway_control`).

**Dev-only "hosted page"** `/debug/mock-gateway/intents/{ref}/succeed|fail`:
* It changes the mock's ledger, then records the notification EXACTLY as Phase 6's signed webhook will:
  `record_notification` -> outbox `PaymentCaptured` / `PaymentFailed` -> Kafka -> consumer.
* It is mounted only in dev/test with `PAYMENT_GATEWAY=mock`; prod settings refuse the mock.
* Prod uses `PAYMENT_GATEWAY=disabled` until Phase 6: ONLINE then answers PAYMENT_METHOD_UNAVAILABLE (COD only).

### 2. Circuit breaker + timeout, one per process
`GuardedGateway` wraps the port:
* each call is capped by `PAYMENT_GATEWAY_TIMEOUT_S` (3 s);
* `PAYMENT_BREAKER_FAILURES` (3) consecutive failures open it for `PAYMENT_BREAKER_RESET_S` (30 s), then one trial
  call;
* every failure becomes `PaymentGatewayUnavailableError`.

It lives on the container (lazily, `payments.dependencies`): a breaker re-created per request would never open.

Tested ("kill the payment mock -> the breaker opens -> the saga compensates", SPEC acceptance): with the provider
down and slow, the first 3 checkouts wait for it, and the next fail fast (< 0.3 s). Each is compensated and answers
the stored 503 PAYMENT_GATEWAY_UNAVAILABLE.

### 3. Saga states
`COUPON_RESERVED -> PAYMENT_PENDING -> PAYMENT_CAPTURED -> ORDER_PLACED -> COMPLETED` (ADR 0011 addendum).

**PAYMENT_PENDING is parked:**
* The intent creation commits, and `POST /checkout` answers 202 with `payment.pay_url`.
* The same key returns the same 202 while pending (7 statements, no step re-run), then the stored final answer.

**A COD saga lives seconds; an ONLINE one waits minutes.** A second checkout of the same cart meanwhile could charge
twice. So: one live checkout per customer, enforced by a partial UNIQUE index on `checkout_sagas(customer_id)` for
non-terminal states (409 CHECKOUT_IN_PROGRESS).

### 4. CAPTURE WINS
The money has moved, so the system follows the money:

| What happens | Result |
|---|---|
| CAPTURED, saga PAYMENT_PENDING | PAYMENT_CAPTURED, then the order is placed. The placement never aborts: the customer paid for the snapshot. A cart edited meanwhile is not checked out. |
| FAILED, saga PAYMENT_PENDING | COMPENSATING: release the coupon and stock, **void** the intent (a declined card can no longer be retried and captured later), store 402 PAYMENT_FAILED |
| FAILED after CAPTURED (reordered) | Ignored |
| CAPTURED after the saga gave up (reordered, or paid on the hosted page after a decline) | The intent is CAPTURED + `needs_refund`. `payment_late_captures_total`, critical alert PaymentLateCaptureNeedsRefund. The refund is Phase 6; until then it is a manual runbook step. |
| No outcome by `PAYMENT_TIMEOUT_S` (600 s) | The recovery job **asks the provider first**. Captured: the order is placed (the notification was late). Otherwise: void and compensate PAYMENT_TIMEOUT (409 PAYMENT_TIMED_OUT). The late notification, if it ever arrives, is then a no-op. |
| Duplicate event | Exactly once: the dedupe marker and the state change commit together (IdempotentDbConsumer) |

The consumer uses COMMUTATIVE ordering with this explicit rule, not a version skip: "capture wins" is a business
rule, not "newest wins".

### 5. One trace per checkout
* The intent stores the checkout request's W3C trace context (`trace_carrier`).
* The provider's notification arrives in a different request, but writes its outbox event with that carrier
  (`OutboxMessage.headers`).
* So the publish, the Kafka hop (traceparent), the consumer, the paid placement and `OrderPlaced` all continue the
  checkout's trace.
* Tested through the real broker with a recording tracer.

### 6. External calls inside a step
`create_intent` and `void` run inside the saga step's transaction, under the saga row lock, bounded by the gateway
timeout (3 s, below the step's lock timeout).
* **Accepted:** the key makes a retried step reuse the same intent (tested: a crash on either side of that commit
  leaves ONE intent at the provider).
* **Not accepted inside a consumer's `apply()`** (ADR 0015 rule): the consumer only moves states; the saga runner
  calls the provider.
* **Pool sizing consequence (found by the benchmark):** each in-flight ONLINE step holds one app DB connection for
  up to the provider's latency.
  * The mock first SHARED the app pool and starved itself (20 concurrent steps on a 20-connection pool). It now owns
    a pool (`MOCK_GATEWAY_POOL_SIZE`), like the external system it imitates.
  * For a real provider (HTTP) the rule stays: size the pool for concurrent checkouts x provider latency, or move the
    call out of the transaction (create the intent first, record it in a second step: Phase 12 if latency demands
    it).

## Alternatives
* **Place the order first, payment as an order attribute (pay later):** rejected for ONLINE. Unpaid orders would
  reach the kitchen (Phase 7) and need cancelling on payment failure. The order exists only once the money does.
* **Re-place the order on a late capture:** rejected. The coupon and stock holds are gone by then and cannot be
  re-acquired reliably; refunding is predictable.
* **Poll the provider instead of events:** used only as the timeout safety net (reconciliation). Events give
  seconds, polling every saga would give minutes and load.
* **Breaker state in Redis (shared across processes):** rejected for now. Per-process breakers open within 3 calls
  each, which is enough; a shared one adds a Redis dependency on the failure path.

## Consequences
* Phase 6 implements the port for real providers (Abstract Factory over `PAYMENT_GATEWAY`), replaces the dev router
  with a signed webhook calling `record_notification`, and adds refunds (consuming `needs_refund`) and the wallet.
  The saga and the consumer do not change.
* New process to deploy: `workers.payments_worker` (consumer group `checkout-payments`).
