# 0032. POS (7c-2): split payment at the counter, GST invoices with gap-free numbers, shift close + Z-report

* Status: Accepted · Date: 2026-10-28 · Phase 7c-2 (follows ADR 0031, 7c-1)
* Code:
  * `app/modules/pos/`:
    * `payments.py`: the tender Strategy (CASH / CARD / UPI / WALLET), `PosPayments` (pay, check, cancel,
      wallet code, settle);
    * `shifts.py`: `PosShifts` (close, report), the pure `report()` and `blockers()`;
    * `models.py`: pos_payments, the shift's close columns, the bill's paid_at;
    * `commands.py`: VoidBill refuses a bill with payments; `service.py`: shift FOR SHARE, the drawer counts cash sales.
  * `app/modules/invoices/` (new):
    * `models.py`, `numbering.py` (financial year, `SERIES/2627/000123`, advisory-lock seq);
    * `builder.py` (InvoiceBuilder + InvoiceDirector), `service.py` (issue once, reads);
    * `consumer.py` (`invoicing` group: online orders at DELIVERED), routers (admin + customer), schemas.
  * `workers/billing_worker.py`; `outlets`: `invoice_series` (create / PATCH until the first invoice).
  * `auth/otp.py`: an optional `binding` in the code's HMAC + a per-purpose message.
  * Migrations `0032` (tables, columns, CHECK swaps NOT VALID -> VALIDATE, the append-only trigger, the series
    backfill) / `0033` (uq_outlets_invoice_series, CONCURRENTLY).
* Tests:
  * `tests/integration/test_pos_payments.py` (8): split card + cash with change, a paid bill is final and its invoice
    immutable, cash / card rules + scope, UPI pending -> check / cancel, wallet with the customer's code, shift close
    with X / Z reports, an online order invoiced at DELIVERED once, the outlet's series;
  * `test_pos_payments_concurrency.py` (5): eight tills -> seq 1..8, a double tap, a race for the last rupee, a close
    racing a drawer write (both orders);
  * `test_pos_payments_queries.py` (pinned counts); `tests/unit/test_pos_payments_units.py` (Hypothesis properties).

## Context
SPEC:
* POS: "split payment, permissioned discounts, GST receipt, shifts, Z-report";
* "Postgres advisory locks (`pg_advisory_xact_lock`): gap-free invoice numbers per outlet/FY";
* "Builder: ... `InvoiceBuilder` ... each with a Director";
* "GST engine (CGST/SGST/IGST, HSN, invoice numbering per outlet/FY, FSSAI on invoice)";
* orders: "invoice PDF".

The plan approved for 7c (D5 / D6) put online invoices at DELIVERED and the wallet at the counter behind the
customer's OTP. The 7c-2 plan (D1-D7) was approved as written, one sub-phase, number format `SERIES/2627/000123`.

## Decision

### 1. Payment happens after "send" (D1), one row per tender (D2)
* A payment goes on a **SENT** bill only (its order exists; the kitchen has it). For takeaway "pay first", the
  cashier sends and pays on the same screen.
* `pos_payments`: bill, order, outlet, the shift whose drawer took it, method, status, amount, CASH tendered / change,
  CARD / UPI reference, UPI pay_url, WALLET customer + ledger entry, the actor.
* **Rules under the bill row lock** (the lock every bill change takes):
  * CAPTURED + PENDING never exceed the order's grand total; a PENDING UPI payment holds its amount while its QR is out;
  * `amount_paise` omitted = everything due.
* **The database backs the rules:**
  * `uq_pos_payments_bill_key` (bill, client_key): a double tap is ONE payment; the same key with another method or
    amount -> 409 IDEMPOTENCY_KEY_REUSED;
  * `uq_pos_payments_pending`: one QR out per bill;
  * CHECKs `cash_math` (tendered >= amount, change = tendered - amount), `wallet_data`, `reference_present`,
    `only_upi_pends`, `captured_data`.
* **Settling:** when captured == grand total, in the same transaction:
  * the bill becomes **PAID** (final; `move()` is still the only writer of its status);
  * the order becomes payment CAPTURED, with method = the one tender used, or the new **SPLIT**;
  * the invoice is issued.
* The order's `captured_paise` stays 0 for counter sales: the money lives in `pos_payments`, and Phase 6's refund
  machinery (which reads captured_paise) never sees a counter sale. Counter refunds are a later phase.

### 2. Four tenders behind one step (Strategy, D3)
`TenderStrategy.take(ctx, payment, request)` fills the tender's columns and status. The invoker (`PosPayments.pay`)
locks, checks the amount, inserts the row and settles; only "how this tender is taken" differs.
* **CASH:** tendered defaults to the amount. Change only on the tender that settles the bill (a part payment with change
  is a mistake: 422). The drawer counts the amount kept, never the tendered cash.
* **CARD:** an external terminal; only its approval reference is stored. A reference with 12+ consecutive digits is
  refused, so a card number (PAN) can never land in the database or the logs.
* **UPI:** `create_intent("pos:<payment id>")` on the guarded gateway (mock now: memory "payments simulation only").
  * The row stays PENDING with the pay_url (the QR).
  * `check` asks the gateway: CAPTURED counts; FAILED or VOIDED frees the amount.
  * `cancel` voids at the gateway, and if the customer paid meanwhile the gateway says CAPTURED and the payment
    counts instead.
  * Gateway down -> 503 PAYMENT_GATEWAY_UNAVAILABLE; nothing is written (the cashier takes another tender).
* **WALLET:**
  * the cashier asks for a code (`/payments/wallet-code` with phone + amount) and the customer receives an SMS that
    names the amount and the outlet;
  * the payment carries phone + amount + code;
  * the code is verified **before** any lock (a wrong guess is counted and committed with nothing else done), then
    one `ORDER_PAYMENT` ledger entry (key `pos:<payment id>`) debits the wallet;
  * a walk-in order gets its `customer_id`, so a later refund knows whose wallet to credit.

### 3. The customer's code is bound to the bill and the amount
* `OtpService.code_hash` takes an optional `binding` that joins the HMAC (`bill:<id>:amount:<paise>`).
* A code sent for "Rs 150.00 on this bill" is worthless for Rs 150.01 or for another bill: the cashier cannot take
  more than the customer was told.
* Unbound codes (login, reset, ...) hash exactly as before (unit test), so nothing issued earlier breaks.
* An unknown phone gets the same answer (throttled before the lookup) and no SMS.
* A code survives a refused payment (e.g. insufficient balance): the consumption rolls back with the transaction.

### 4. No void and no reversal once money is in (D4)
* VoidBill refuses a SENT bill with any CAPTURED or PENDING payment (409 POS_BILL_HAS_PAYMENTS), checked under the
  bill lock that every payment also takes, so no payment can slip in between. A PAID bill cannot be voided at all
  (it is final).
* The only "undo" is cancelling a pending UPI QR. A captured payment comes back through the refund workflow (later).

### 5. The GST invoice: one per order, gap-free numbers per outlet per financial year (D5)
* **`invoices`** (append-only: a trigger refuses UPDATE / DELETE for every role):
  * the number, the financial year, the seq;
  * the seller as at issue (name, GSTIN, FSSAI, address, state);
  * the place of supply + supply kind, the lines (items with HSN; charged fees with SAC), each with its CGST / SGST /
    IGST;
  * the totals and the payments.
* CHECKs: total = taxable + taxes; intra-state has no IGST, inter-state only IGST.
* **No buyer PII:** a B2C invoice under the threshold needs no name or address, so account erasure never touches a tax
  record.
* **Builder + Director:**
  * `InvoiceBuilder` collects the parts in any order, and `check()` refuses lines / taxes / payments that do not add
    up to the order before a number is taken;
  * `InvoiceDirector.counter_sale` (tenders = captured pos_payments) and `.online_order` (wallet part + the checkout
    method).
* **Numbering** (the same technique as KOT numbers, ADR 0029):
  * `pg_advisory_xact_lock(INVOICE_NUMBER, hash(outlet, FY))` -> `max(seq) + 1` -> INSERT, in the issuing
    transaction;
  * a rollback leaves no gap (a sequence would); `uq_invoices_outlet_fy_seq` is the backstop;
  * the lock is the LAST lock any issuer takes.
* **The financial year** runs April - March, computed from the transaction's clock (now() = issued_at) in the
  **outlet's** time zone: 31 March 23:59 IST and 1 April 00:00 IST are different years even though both are 31 March
  in UTC (unit test).
* **Format `SERIES/2627/000123`**:
  * at most 16 characters (the GST limit), unique per GSTIN per year because a series belongs to ONE outlet
    (`uq_outlets_invoice_series`, deleted outlets included);
  * a custom series is 1-4 characters starting with a letter;
  * without one, the DB assigns 4 digits from `outlet_invoice_series_seq`, so the two forms never collide;
  * a series cannot change once the outlet has invoices (409 INVOICE_SERIES_LOCKED);
  * up to 999,999 invoices per outlet per year (then an operator gives a new series: alerted by an error, never a
    wrong number).
* **When:**
  * a counter sale: in the transaction of the payment that settles the bill;
  * an online order: when it becomes **DELIVERED**, by the `invoicing` consumer (new `workers.billing_worker`).
* **The consumer** is COMMUTATIVE with a DB-state gate:
  * it locks the order, and issues only for an ONLINE order that is DELIVERED and has no invoice;
  * a duplicate finds the invoice; a counter sale is skipped (it was invoiced when paid);
  * every other order event is acknowledged without a transaction.
* Both channels share one numbering per outlet, so an outlet's sequence covers everything it sold.
* **Reads:**
  * admin `GET /outlets/{id}/invoices?financial_year=` (newest first, keyset on seq) and `/{invoice_id}`, with
    `order:read` at outlet scope;
  * customer `GET /orders/{id}/invoice` (own order only; 404 INVOICE_NOT_ISSUED until issued);
  * JSON only: the PDF (lazy Proxy, SPEC) comes with the reporting / media phase.

### 6. Shift close with counted cash, X / Z reports (D6)
* **Expected cash** = float + cash sales (kept) + cash in - cash out. **Variance** = counted - expected; a variance
  above `POS_VARIANCE_REASON_PAISE` (default Rs 100) needs a reason (422).
* **Refused while** the shift has an OPEN bill, a SENT-but-unpaid bill, or a PENDING payment (409 POS_SHIFT_NOT_CLEAR,
  with the counts). HELD bills do not block: whoever resumes one takes it onto their shift.
* **Z-report** (frozen onto the shift row at close, never recomputed):
  * bills per status + discounted;
  * the paid bills' subtotal / discount / packaging / taxable / CGST / SGST / IGST / total;
  * the value voided after send;
  * tenders per method (count, amount, change) and collected;
  * the drawer;
  * the first / last invoice number.
* An **X-report** is the same figures for an open shift, recomputed on each read.
* **Attribution:** sales belong to the bill's shift, tenders to the drawer that took them.
* **Cost:** 4 aggregate statements whatever the shift's size (pinned).
* **Concurrency:** the close locks the shift FOR UPDATE; a payment, a cash movement and a new bill lock it FOR SHARE.
  They finish before the close reads the figures, or wait and then find no open shift (READ COMMITTED re-checks the
  row) -> 409 POS_SHIFT_REQUIRED. Tested in both orders.
* **Who:** your own shift with `pos:operate`; someone else's (an abandoned drawer) with `pos:shift_manage` (a manager),
  otherwise 404. Reports with `pos:z_report`.

### 7. Permissions: reuse, no new codes (D7, deviation)
The plan proposed `pos:pay`, `pos:close_shift` and `invoice:read`. The catalogue already had `pos:shift_manage` and
`pos:z_report`, and new codes would need a permission migration and role re-grants for no gain:
* paying and closing one's own shift = `pos:operate` (the cashier's job);
* closing another's shift = `pos:shift_manage`;
* reports = `pos:z_report`;
* invoices = `order:read` (every role that may see the orders behind them: cashier, manager, accountant).

### Lock orders (CONCURRENCY.md)
* **Payment:** bill -> shift (SHARE) -> order -> (payments, under the bill lock) -> the customer's wallet row ->
  INVOICE_NUMBER (advisory, last).
* **Void:** bill -> order -> its tickets -> stock -> coupon (7c-1, unchanged).
* **Online invoice:** order -> INVOICE_NUMBER.
* **Close:** shift (UPDATE) only.

No path takes an order and then a bill, or the advisory lock before a row lock, so there is no cycle. The wallet's
`SET LOCAL lock_timeout` is reset after its post, so the numbering lock that may follow is not bounded by the wallet's
timeout.

## Consequences
* **First deploy of the billing worker:** a NEW consumer group starts at the earliest retained offset, so it would
  invoice every online order delivered inside Kafka's retention, numbered and dated at that moment (seen in the live
  run: 3 orders from earlier runs). Unless that backfill is wanted, create the group at the latest offset before the
  first start (`kafka-consumer-groups --group invoicing --topic foodapp.orders.events.v1 --reset-offsets --to-latest
  --execute`).
* A counter sale is now complete end to end: bill -> kitchen -> paid -> invoiced -> in the shift's Z-report.
* Online orders get a tax invoice without the checkout's latency (asynchronous, at delivery). If the billing worker is
  down, invoices wait in Kafka (FAILURE_MODES), and nothing else is affected.
* **Not in 7c-2:**
  * refunds / credit notes of counter sales;
  * B2B invoices (buyer GSTIN);
  * the PDF;
  * a "PosPaid" / "InvoiceIssued" event (reports in Phase 11 read the tables);
  * auto-expiry of a forgotten pending UPI (the cashier checks or cancels it; it blocks the close, so it cannot be
    lost).
