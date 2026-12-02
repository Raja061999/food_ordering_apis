# 0026. Real payments: an infrastructure family, the Razorpay adapter, signed webhooks, verification

* Status: Accepted · Date: 2026-10-25 · Phase 6a (wallet: 6b)
* Code:
  * `app/infra/factory.py` (InfraFactory: local / cloud families)
  * `app/modules/payments/`:
    * `razorpay.py` (adapter + both signatures)
    * `webhooks.py` (`POST /webhooks/payments/razorpay`)
    * `verification.py` + `router_customer.py` / `router_admin.py`
    * `gateway.py` (refund ops on the port; `PaymentGatewayRejectedError`)
  * migration `0024`
* Tests:
  * `tests/unit/test_razorpay_adapter.py`: adapter against the fake, signatures, receipts, families, settings;
  * `tests/integration/test_payments_razorpay.py`: end to end against the fake Razorpay on a real port;
  * `tests/integration/razorpay_fake.py`.

## Context
5b-2 built checkout's payment rules against a mock behind the `PaymentGateway` port (ADR 0022). Phase 6 has to take
real money:
* a real provider's API;
* its notifications, which anyone on the internet can POST;
* the "the customer says they paid" callback;
* an operator's way to recover a lost notification.

None of these may change the saga.

## Decision

### 1. One family of adapters, chosen once (Abstract Factory)
`InfraFactory` builds the payment gateway, SMS / email senders and storage of ONE family:

| Family | Gateway | SMS / email | Storage |
|---|---|---|---|
| **local** (dev / test) | mock, disabled, or Razorpay with **test keys only** (`rzp_test_…`, its sandbox) | the dev mailbox | S3 API on SeaweedFS |
| **cloud** (prod) | Razorpay or disabled | Phase 10 adapters; until then dropped and logged | AWS S3 |

* `INFRA_FAMILY` (unset: cloud in prod) is the single decision.
* Settings refuse a gateway outside the family, live keys in the local family, and a local family in prod.
* Every gateway is wrapped in `GuardedGateway` (breaker + timeout).
* A provider *refusal* (`PaymentGatewayRejectedError`) does not count against the breaker: the provider is up.
* The container builds its own S3 adapter (core imports no feature module); a unit test pins that it is the factory's
  type.

### 2. The adapter maps Razorpay to the port
* An intent is a Razorpay **order** with `payment_capture=1`.
* **Creation is idempotent:** the receipt is derived from our key, and an existing order with it is reused, so a
  retried saga step never creates a second order.
* **Status:**
  * `paid`, or a captured / refunded payment -> CAPTURED;
  * every attempt failed -> FAILED;
  * otherwise -> REQUIRES_PAYMENT.
* **Void:** Razorpay has no cancel-order API. `void` reports the status, and capture still wins. A capture that
  happens later arrives by webhook as a late capture, which is refunded automatically (ADR 0027).
* **Refunds** are idempotent on our key: the payment's refunds are searched for it (in `notes`) before one is created.
* **Errors:**
  * transport, timeout, 5xx, 429 and 401 -> unavailable (retryable). A 401 is logged as an error: our credentials.
  * any other 4xx -> rejected (`<razorpay code>`).

### 3. The signed webhook: verified before anything is written
`POST /webhooks/payments/razorpay` lives on the root app, outside both surfaces: there is no JWT, the signature is
the authentication. The checks, in this order:

| # | Check | Refusal |
|---|---|---|
| 1 | HMAC-SHA256 of the **raw** body, constant-time compare. Two secrets may be active (rotation: current, then previous). | 401 WEBHOOK_SIGNATURE_INVALID; security log + metric |
| 2 | `created_at` older than `WEBHOOK_MAX_AGE_S` (48 h; Razorpay retries for 24 h). This bounds the replay window, because ids are pruned after `WEBHOOK_EVENT_RETENTION_DAYS` (14 d), which Settings forces to be longer than the window. | 400 WEBHOOK_REJECTED |
| 3 | The event id (`X-Razorpay-Event-Id`) is inserted once into `payment_webhook_events`, **in the same transaction as its effect**. | none: the same id again is ACKNOWLEDGED (200 "duplicate", the provider retries until it sees 2xx), never applied twice |

* **Effects:** payment events go to the SAME `record_notification` as the mock (outbox -> Kafka ->
  `checkout-payments`). Refund events settle the refund.
* An unknown intent or event type is acknowledged and counted (`payment_webhooks_total{outcome}`).
* Webhooks have their own rate-limit group: providers burst from a few IPs.
* **Alert:** PaymentWebhookBadSignatures.

### 4. Verification
* **Customer** (`POST /payments/razorpay/verify`): the Checkout callback's signature (HMAC of `order_id|payment_id`
  with the key secret) proves only that the client saw that payment. **The provider is then asked.** Captured -> the
  capture is recorded now (the order is placed without waiting for the webhook; the webhook later is a no-op). A
  correct signature over an unpaid payment records nothing (tested, mutation-checked).
* **Admin** (`payment:verify`, audited): asks the provider for one intent and reconciles. Captured there but not here
  -> recorded; failed there while pending here -> recorded. For a lost webhook. The provider call runs inside the
  audited transaction: admin-only and rare, bounded by the gateway timeout.

## Alternatives
* **Settings per adapter, no family:** four switches that can disagree (a mock gateway next to live SMS). The family
  makes it one decision, and Settings can refuse the bad combinations.
* **Trust the Checkout signature alone:** the signature proves the client holds a payment id, not that money moved.
  Asking the provider costs one call.
* **Reject duplicate webhooks with 409:** the provider would retry them forever. Acknowledge, never re-apply.
* **A timestamp-only replay window (5 minutes):** Razorpay retries for 24 h, so a short window refuses legitimate
  retries. The event id is the real replay protection; the age bound makes pruning safe.

## Consequences
* Adding Stripe = another adapter + a webhook verifier; the saga, the consumer and refunds are unchanged.
* The fake Razorpay (`tests/integration/razorpay_fake.py`) is the contract the adapter is tested against. Real
  sandbox runs use test keys in the local family.
* **Not done** (honest gaps):
  * no live call to Razorpay from CI (no keys in the repo);
  * Razorpay order creation has no server-side idempotency key: the receipt lookup closes the retry gap, but two
    *concurrent* first creations for one key could each create an order. Only one is ever paid: the saga row lock
    serializes the step.
