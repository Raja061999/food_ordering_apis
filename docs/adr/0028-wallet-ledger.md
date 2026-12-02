# 0028. The wallet: an immutable double-entry ledger, wallet-first payments, maker-checker adjustments

* Status: Accepted · Date: 2026-10-26 · Phase 6b (payments stay on the mock simulation; no real provider)
* Code:
  * `app/modules/wallet/`:
    * `ledger.py` (the ONE write: `Ledger.post`)
    * `topups.py`, `adjustments.py` (maker-checker), `reconciliation.py`, `ports.py` (deletion), routers, `models.py`
  * `checkout/states.py` (the WALLET step + reversal), `checkout/facade.py` (the wallet part)
  * `payments/refunds.py` (refund destinations), `payments/consumer.py` (top-up outcomes)
  * migrations `0025` (tables, triggers, CHECK swaps) / `0026` (index, CONCURRENTLY)
* Tests:
  * `tests/integration/test_wallet_ledger.py`: postings, DB rules, 50 concurrent debits, 20 same-key posts, a
    Hypothesis property;
  * `test_wallet.py`: top-ups, adjustments, verifier, deletion;
  * `test_wallet_checkout.py`: WALLET, split, compensation, crash, refunds by destination;
  * 11 mutants (10 killed, 1 equivalent).

## Context
SPEC: "Wallet = immutable double-entry ledger; balance changes only inside one transaction with row lock; CHECK
(balance >= 0)", "50 concurrent wallet debits never overdraw", "admin credit/debit with approval + reconciliation".
The wallet is money: every movement must be explainable forever, never lost, never doubled.

## Decision

### 1. Double entry, enforced by the database
* Every movement is one `ledger_entries` row with two `ledger_lines`: the customer's account and a system account
  (GATEWAY_CLEARING, SALES, REFUNDS, ADJUSTMENTS), signed, summing to 0.
* **Append-only:** a trigger refuses UPDATE and DELETE on entries and lines. A fix is a new, reversing entry.
* **Balanced:** a DEFERRABLE INITIALLY DEFERRED constraint trigger refuses, at COMMIT, any entry whose lines do not
  sum to 0 (or that has fewer than 2 lines).
* **Never negative:** `CHECK (balance_paise >= 0)` on customer accounts.
* **Idempotent:** UNIQUE `idempotency_key` per entry: `topup:<id>`, `checkout:<saga>:wallet`, its `:reversal`,
  `adjustment:<id>`, and the refund's own key.
* All four rules are tested by trying to break them with SQL.

### 2. One lock, never a hot row
* `Ledger.post` locks ONLY the customer's account row (`FOR UPDATE`, `WALLET_LOCK_TIMEOUT_MS` -> 503 WALLET_BUSY).
  It checks the key before AND under the lock, refuses an overdraft and a balance over the limit, and writes the
  entry, the two lines and the stored balance in the caller's transaction.
* **System accounts store no balance** (CHECK: 0) and are never locked. Their balance is the sum of their lines. A
  stored SALES balance would make every wallet payment of every customer wait on one row.
* The wallet row is always the LAST lock: saga -> cart -> coupon -> wallet; order -> intent -> refund -> wallet.
* **Tested:**
  * 50 concurrent debits of 1000 on a balance of 10,000: exactly 10 succeed, the balance is 0, no drift;
  * 20 concurrent posts of one key: one entry;
  * a property test over random credit / debit sequences: balance = the sum of the lines, never negative, the
    ledger sums to 0.

### 3. Paying with the wallet
* **How a checkout uses the wallet:**
  * `payment_method=WALLET`: the wallet pays everything. Not enough -> 409 INSUFFICIENT_WALLET_BALANCE before
    anything is written.
  * `use_wallet=true`: the wallet pays what it holds first, the rest by COD or ONLINE. A wallet covering everything
    makes it a WALLET order.
  * The COD cap applies to the cash part only.
* **The saga step:**
  * The part is decided at pricing from the balance (read without a lock). A WALLET_DEBITED step (only when there
    is a wallet part: other checkouts take no extra step and cost the same statements) debits it under the lock.
  * Spent meanwhile -> compensate INSUFFICIENT_WALLET_BALANCE.
  * Compensation posts the reversal (a declined card gives the wallet part back: tested).
* **The order:** `wallet_applied_paise` = the wallet part, `payable_paise` = the rest. `captured_paise` =
  everything paid electronically (ONLINE capture + wallet part), so the 5c refund-due formula
  `max(captured - grand total, 0) - refunds issued` covers split payments unchanged. A modify keeps the wallet part,
  capped at the new total.

### 4. Refund destinations (approved D2)
* **To the gateway first:** a refund goes back through the provider that took the money, up to what it still holds;
  the rest goes to the wallet.
* **All to the wallet** when the customer asks at cancel time (`refund_to_wallet`), or when nothing was paid through
  a gateway (WALLET / COD + wallet).
* **A WALLET refund settles at once:** a REFUND entry keyed by the refund's own key, in the settle transaction.

### 5. Top-ups: capture wins
* A top-up is a payment intent of purpose TOPUP (the mock simulation). Its capture is credited by the SAME payments
  consumer (exactly once), and a pending top-up past its deadline is reconciled by asking the provider first.
* **Money that arrives is always credited**, even after the top-up failed or expired on our side. The wallet limit
  is enforced when the top-up is created, not when the money arrives.

### 6. Staff adjustments: four eyes
* One person requests (`wallet:adjust_request`), ANOTHER approves (`wallet:adjust_approve`); the decider is never
  the requester (403, and CHECK `four_eyes` in the database).
* Every adjustment needs approval (approved D4); `version` refuses a stale screen; a debit the wallet cannot cover is
  refused at approval. Every write is audited.

### 7. Verification
`wallet.verify_ledger` (daily, report-only) checks:
* stored balance = sum of lines;
* every entry balanced;
* the ledger total = 0;
* each credited top-up = its entry.

It feeds the gauge `wallet_ledger_drift` (alert WalletLedgerDrift), alongside `scripts/verify_wallet.py`. It is
tested against injected corruption.

## Alternatives
* **A balance column only, no ledger:** cannot explain a balance, cannot be reconciled, and a bug overwrites
  history.
* **Balance = SUM(lines) on every read, no stored balance:** correct, but an overdraft check then needs a lock on
  something anyway, and reads grow with history. Storing the customer balance under its row lock, and verifying it
  against the lines daily, gives both O(1) reads and an audit.
* **Locked system-account balances:** a global hot row (see section 2).
* **Expiring balances:** out of scope (approved D3).

## Consequences
* **Equivalent mutant:**
  * "A resumed saga debits again" survives, because the debit and the move to WALLET_DEBITED commit together: a
    resumed saga is never back in COUPON_RESERVED after a debit.
  * The idempotency key is belt and braces, recorded here as a reason, not a missing test.
* **Account deletion:** an account with a wallet balance cannot be deleted (the real WalletPort).
* **POS and loyalty** (later phases) post through `Ledger.post` with their own entry kinds and system accounts.
