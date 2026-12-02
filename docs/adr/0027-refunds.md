# 0027. Refunds: plan under the order lock, issue outside any transaction, exactly once at the provider

* Status: Accepted · Date: 2026-10-25 · Phase 6a (refund to wallet: 6b)
* Code:
  * `app/modules/payments/refunds.py` (plan / issue / settle)
  * `models.py` (`Refund`, `MockGatewayRefund`)
  * scheduler job `payments.refunds` (every minute)
  * `orders/maintenance.py` (`REFUNDS_ISSUED` check)
  * alerts `docker/prometheus/alerts/payments.yml`
* Tests:
  * `tests/integration/test_refunds.py`: partial -> full -> REFUNDED, crash after the provider's answer, 5
    concurrent issuers, outage, provider failure up to the cap, late capture, refunds racing modifies;
  * `test_payments_razorpay.py`: through Razorpay + its refund webhook;
  * 11 mutation checks.

## Context
5c derives what an order owes back (`refund_due_paise`, ADR 0024), and 5b-2 flags money captured after a checkout
gave up (`needs_refund`). Someone has to send that money back. Refunds are the place where a crash, a retry or a
second worker can most easily pay the customer twice.

## Decision

### 1. Three steps
1. **Plan** (one transaction per order, **under the order row lock**):
   * a refund row REQUESTED for the amount due, keyed `refund:<order>:v<order version>`;
   * **the amount moves from `refund_due_paise` into `refunds_issued_paise` in the same transaction**;
   * a late capture is planned under the intent row lock, keyed by the intent.
2. **Issue:**
   * claim REQUESTED rows (and PROCESSING rows untouched for `REFUND_CLAIM_TIMEOUT_S`) with `FOR UPDATE SKIP
     LOCKED` -> PROCESSING, committed;
   * then call the provider with **no transaction open**: a slow provider holds no lock and no connection.
3. **Settle** (lock order: order -> intent -> refund):

| Answer | Effect |
|---|---|
| PROCESSED | SUCCEEDED; the intent's `refunded_paise`; payment statuses PARTIALLY_REFUNDED / REFUNDED. A **cancelled** order whose money is all back becomes **REFUNDED through `OrderStateMachine`** (approved D4; partial refunds after a modify leave the status). |
| PENDING | Wait: the refund webhook settles it, or the next run polls it. |
| FAILED or rejected | The amount is owed again (`refunds_issued` back, `refund_due` re-derived). The next run plans a NEW row for the new order version. After `REFUND_MAX_FAILURES` (3) the order is **blocked**: alert RefundsBlocked; a human decides. |
| Provider unavailable | The claim is released; the next run retries (the breaker decides how hard). |

### 2. Why `refunds_issued_paise` counts requested refunds
`refunds_issued_paise` counts refunds REQUESTED, PROCESSING or SUCCEEDED, never FAILED ones. So the 5c formula
`refund_due = max(captured - payable, 0) - refunds_issued` is true at every moment:
* a modify while a refund is in flight cannot owe the same money twice;
* the ONLINE cap `payable <= captured - refunds_issued` already counts it.

The verifier checks `refunds_issued = sum(non-failed refunds)` per order (REFUNDS_ISSUED).

### 3. Exactly once at the provider
* The refund key IS the provider's idempotency key:
  * mock: UNIQUE key in its own ledger;
  * Razorpay: the payment's refunds are searched for the key in `notes` before creating one.
* A crash between the provider's answer and our commit leaves the row PROCESSING. After the claim timeout it is
  issued again and the provider returns the SAME refund (tested: one provider refund).
* Two issuers never take the same row (SKIP LOCKED + PROCESSING at claim). Even without that, the provider key would
  still hold. The mutation removing BOTH is the one that refunds twice (killed).

### 4. The provider that took the money gives it back
A refund is issued only through the gateway that captured the payment (`payment_intents.gateway`), never through
"whichever provider is configured now". After a provider switch, a refund for the old provider waits (REQUESTED;
`refund_outcomes_total{outcome="wrong_provider"}`; critical alert RefundsWrongProvider) instead of being sent to a
provider that has never seen the payment, which would be rejected three times and then blocked. Found by the 6a live
run (story 33). Tested and mutation-checked.

### 5. Approved defaults
* Refunds go back to the original payment method (wallet in 6b).
* REFUNDED is the status of a fully refunded cancelled order only.
* Every refund emits RefundRequested / RefundSucceeded / RefundFailed on `foodapp.orders.events.v1`, with
  `aggregate_version = order.version`.

## Alternatives
* **Refund inside the cancel / modify request:** the customer would wait for the provider, and a provider outage
  would fail a cancel. A row + a job makes it durable and retryable, and the request stays local.
* **`refunds_issued` only on success:** while a refund is in flight, `refund_due` would still show it, so the next
  run (or a modify) would plan it again: a double refund on a slow provider.
* **Retry a failed refund on the same row:** the provider may have recorded the failure under that key. A new row
  for the new order version is a new, honest attempt, and the history keeps every try.

## Consequences
* A planned refund bumps the order's version: a modify-preview taken just before answers 409 STALE_VERSION (reload).
  This is accepted: it is rare and correct.
* 6b (wallet) adds "refund to wallet" as another settle target; the plan and the keys do not change.
* **Found while building:** the app's sessions do not autoflush, while the tests' own session factories did. The
  "open refunds" count missed the refund being settled, so a fully refunded cancelled order stayed CANCELLED through
  the webhook path only. Fixed with an explicit flush. Every 5c / 6a test now uses the app's
  `build_session_factory`, so tests run with production session settings (story 32).
