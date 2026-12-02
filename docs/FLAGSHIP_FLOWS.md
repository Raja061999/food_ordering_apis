# Flagship flows

Four flows are built in depth (SPEC Part 6); each gets a sequence diagram, its failure cases and a benchmark table.

1. **Checkout saga**: idempotency, locking, payment adapter, compensations. **5b-1 (COD) and 5b-2 (ONLINE via the
   PaymentGateway port, mock provider) done; 5c: modify / cancel while PENDING (section 1b); real providers +
   refunds: 6a (section 1c); wallet: 6b.**
2. **Dispatch**: PostGIS nearest rider, SKIP LOCKED, assignment strategies, WebSocket tracking (Phase 9).
3. **Inventory**: FEFO, optimistic locking, concurrency tests, low-stock events (Phase 8). **8a done (section 3):
   recipes, holds, FEFO / FIFO deduction when cooking starts, the stock ledger, StockLow. 8b-1 done (section 3b):
   suppliers, purchase orders with four eyes, goods received as costed batches. 8b-2 done (section 3c): wastage and
   transfers between outlets, value conserved. 8c-1 done (section 3d): stock counts. 8c-2 / 8c-3 to come.**
4. **Notifications**: outbox -> Kafka -> per-channel consumers, retry topics, DLQ, replay (Phase 10).

---

## 1. Checkout saga (5b-1: cash on delivery)

ADR 0011 (orchestrated saga), ADR 0021 (idempotency keys), ADR 0018 / 0019 (pricing, GST), ADR 0013 (coupon holds).

### Sequence (happy path, COD)
```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as POST /checkout (CheckoutFacade)
    participant R as Redis
    participant PG as Postgres
    participant SR as CheckoutSagaRunner
    participant OB as Outbox publisher
    participant K as Kafka

    C->>API: Idempotency-Key + {address_id, COD, pricing_hash}
    API->>PG: key known? (uq_idempotency_keys_customer_scope_key)
    PG-->>API: no
    API->>R: SET lock:checkout:{customer} NX PX (advisory, fail-open)
    API->>PG: price the cart (4-5 statements, never a cache)
    API->>API: chain: has items -> checkout_ready -> hash unchanged -> COD
    API->>PG: INSERT saga (PRICED, frozen snapshot) + INSERT key (IN_PROGRESS), ONE transaction
    loop each step: lock saga row FOR UPDATE, do the work, write state, COMMIT
        SR->>PG: PRICED -> STOCK_RESERVED (StockPort: no-op until Phase 8)
        SR->>PG: STOCK_RESERVED -> COUPON_RESERVED (coupon row FOR UPDATE, hold `checkout:<saga>`)
        SR->>PG: COUPON_RESERVED -> ORDER_PLACED (cart FOR UPDATE + version check, COD redeem,<br/>order + lines + log, cart CHECKED_OUT, OrderPlaced -> outbox)
        SR->>PG: ORDER_PLACED -> COMPLETED (store the 201 on the key)
    end
    API->>R: release (Lua compare-and-delete)
    API-->>C: 201 {saga_id, order}
    OB->>PG: claim unpublished (SKIP LOCKED)
    OB->>K: foodapp.orders.events.v1, key = order id, envelope + trace context
```

### Saga states
```mermaid
stateDiagram-v2
    [*] --> PRICED: validated + priced, saga + key inserted
    PRICED --> STOCK_RESERVED
    STOCK_RESERVED --> COUPON_RESERVED
    COUPON_RESERVED --> ORDER_PLACED: one transaction (point of no return)
    ORDER_PLACED --> COMPLETED: answer stored
    PRICED --> COMPENSATING: abort / deadline
    STOCK_RESERVED --> COMPENSATING: COUPON_LIMIT_REACHED, COUPON_INVALID / EXPIRED, deadline
    COUPON_RESERVED --> COMPENSATING: CART_CHANGED, deadline
    COMPENSATING --> FAILED: coupon + stock released, failure stored
    COMPLETED --> [*]
    FAILED --> [*]
```

### Failure cases (each has a test)
| Case | What happens | Test |
|---|---|---|
| Client retries (timeout, double tap), same key and body | Stored answer replayed byte for byte; 1 statement; no second order | `test_same_key_replays_and_a_different_body_is_refused` |
| Same key, different body | 409 IDEMPOTENCY_KEY_REUSED | same |
| Same key sent 8x at once | One order; losers 409 IDEMPOTENCY_IN_PROGRESS / CHECKOUT_IN_PROGRESS; afterwards the stored 201 | `test_same_key_sent_concurrently_gives_one_order` |
| 8 different keys at once (double submit) | One order (Redis lock); the others 409 | `test_double_submit_with_different_keys_gives_one_order[redis_up]` |
| Same, **Redis down** | Lock fails open; the DATABASE still allows one order (cart row lock + ACTIVE + version, UNIQUE cart_id) | `...[redis_down]` |
| Blocked cart (no address, min order, unavailable, closed), price changed, empty cart, COD only | 422 / 409 with the issues and `data.pricing`; **nothing written**, the key can be reused | `test_refusals_write_nothing` (5 cases) |
| Crash before / after the COMMIT of ANY step (4 x 2) | Saga keeps its last committed state; same-key retry or the recovery job finishes it; exactly 1 order, 1 OrderPlaced, coupon redeemed once | `test_crash_at_every_step_still_gives_exactly_one_order` (16 cases) |
| Coupon's last use taken between pricing and reserve | COUPON_LIMIT_REACHED in the saga, compensated | `test_fifty_buyers_race_for_ten_coupon_uses` |
| Customer edits the cart while the saga runs | CART_CHANGED at placement; coupon hold released; cart stays ACTIVE | `test_cart_changed_mid_saga_compensates_and_releases_the_coupon` (+ crash inside compensation, 2 cases) |
| Saga stuck past its deadline | Recovery compensates (DEADLINE_EXCEEDED, key answers 409 CHECKOUT_FAILED); a stuck ORDER_PLACED is COMPLETED, never undone | `test_past_the_deadline_recovery_compensates_but_never_undoes_a_placed_order` |
| Hot coupon row (flash sale) | Lock waits retried in place (jittered, logged with reason); deadlocks asserted to be ZERO | `test_fifty_buyers_race_for_ten_coupon_uses` |
| Customer deletes the account later | Order still renders from its own snapshot | `test_order_snapshot_still_renders_after_the_customer_is_deleted` |
| Kafka down at placement | The order commits with its outbox row; published when Kafka is back (ADR 0009) | outbox tests (3b-2 / 4a) |

### Sequence (ONLINE, 5b-2)
```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as POST /checkout
    participant SR as Saga runner
    participant GW as GuardedGateway (breaker + timeout)
    participant P as Provider (mock)
    participant PG as Postgres
    participant OB as Outbox publisher
    participant K as Kafka
    participant W as payments worker (checkout-payments)

    C->>API: Idempotency-Key + {ONLINE, pricing_hash}
    API->>SR: PRICED -> STOCK_RESERVED -> COUPON_RESERVED (as COD)
    SR->>GW: create_intent(key = checkout:<saga>, payable)
    GW->>P: (idempotent on the key)
    SR->>PG: intent row (trace carrier) + PAYMENT_PENDING, ONE commit
    API-->>C: 202 {saga_id, payment: {intent_id, pay_url, expires_at}}
    C->>P: pays on the hosted page
    P->>PG: notification -> outbox PaymentCaptured (with the CHECKOUT's trace context)
    OB->>K: foodapp.payments.events.v1 (key = intent id)
    K->>W: PaymentCaptured
    W->>PG: ONE tx: dedupe marker + intent CAPTURED + saga PAYMENT_CAPTURED
    W->>SR: run: place the order (coupon redeemed, OrderPlaced) -> COMPLETED (201 stored on the key)
    C->>API: same key (or GET /checkout/{saga_id}) -> 201 with the order
    Note over SR,P: no outcome by PAYMENT_TIMEOUT_S: recovery ASKS the provider -> captured: place / else void + compensate
```

### Failure cases (ONLINE, each has a test)
| Case | What happens | Test |
|---|---|---|
| Card declined | COMPENSATING: coupon released, intent voided at the provider (the hosted page refuses a retry), 402 PAYMENT_FAILED stored | `test_declined_payment_compensates_and_the_intent_can_no_longer_be_paid` |
| Decline then a successful retry, notifications reordered / duplicated | Capture first: order placed, the failure ignored. Failure first: compensated, the provider says CAPTURED at void time -> kept + `needs_refund`. Every event exactly once | `test_reordered_and_duplicated_payment_events` (2 orders x each event twice) |
| No notification by `PAYMENT_TIMEOUT_S` | Recovery asks the provider: nothing paid -> void + PAYMENT_TIMEOUT; paid (notification late) -> order placed, the late event a no-op | `test_payment_timeout_is_reconciled_with_the_provider` (2) |
| Provider down | Breaker opens after 3 failures (then fail fast); each checkout compensates, 503 PAYMENT_GATEWAY_UNAVAILABLE stored | `test_provider_down_compensates_and_the_breaker_opens` |
| Crash before / after the intent's commit, or the paid placement's (consumer) | One intent at the provider, one order, coupon redeemed once (retry or recovery) | `test_online_crash_at_every_step_still_gives_one_intent_and_one_order` (8) |
| A second checkout while a payment is pending | 409 CHECKOUT_IN_PROGRESS (partial UNIQUE: one live saga per customer) | `test_one_live_checkout_per_customer` |
| One trace | checkout -> payment.create_intent -> notification publish -> Kafka -> consumer -> OrderPlaced, one trace id | `test_one_online_checkout_is_one_trace_across_kafka` |

## 1b. After checkout: modify and cancel while PENDING (5c)

ADR 0024 (price lock, post-redemption coupon mode, derived refund due), ADR 0025 (revisions as Memento). ONE
transaction per change (no saga: everything is in this database); lock order order row -> stock -> coupon row.

### Sequence: preview, then modify
```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as OrderChangeService
    participant PG as Postgres
    participant OB as Outbox publisher
    participant K as Kafka

    C->>API: POST /orders/{id}/modify-preview {lines, address_id, expected_order_version}
    API->>PG: order + now() (DB clock), lines, catalog (1 statement, all lines), zone at the point [+ coupon]
    API->>API: guards (PendingState, version, window from pending_at, count)<br/>price lock -> PricingSnapshot -> PricingEngine (pure)<br/>coupon: POST_REDEMPTION mode; refund due derived
    API-->>C: 200 {pricing, pricing_hash, refund_due, coupon outcome, blocking_issues} (nothing written)
    C->>API: POST /orders/{id}/modify + Idempotency-Key {same body + expected_pricing_hash}
    API->>PG: key known? (replay without a lock)
    API->>PG: SET LOCAL lock_timeout; SELECT order, now() FOR UPDATE
    API->>PG: key again UNDER the lock (a same-key waiter replays here)
    API->>API: guards + re-price + refusals (blocked / coupon / total increase / COD cap / hash), nothing written yet
    API->>PG: INSERT revision n (Memento: the order BEFORE, point copied in SQL)
    API->>PG: DELETE + INSERT lines; StockPort.replace(old, new)
    API->>PG: UPDATE orders ... WHERE version = seen (CAS), event_version = new version
    API->>PG: coupon row FOR UPDATE LAST: adjust in place | release (dropped)
    API->>PG: INSERT key (COMPLETED + answer) + INSERT outbox OrderModified, COMMIT
    API-->>C: 200 {changed, revision_no, order (version + 1, modifiable_until)}
    OB->>K: foodapp.orders.events.v1 OrderModified (aggregate_version = order.version)
```

### Sequence: cancel
```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as OrderChangeService
    participant SM as OrderStateMachine
    participant PG as Postgres

    C->>API: POST /orders/{id}/cancel + Idempotency-Key {reason}
    API->>SM: lock(order) -> SELECT order, now() FOR UPDATE
    API->>API: PendingState.can_customer_cancel (no window)
    API->>PG: StockPort.replace(lines, [])
    SM->>PG: UPDATE orders SET status = CANCELLED, refund_due = captured - issued<br/>WHERE status = PENDING AND version = seen (CAS) + status-log row
    API->>PG: coupon row FOR UPDATE LAST: REDEEMED -> RELEASED (counters -1)
    API->>PG: INSERT key + outbox OrderCancelled, COMMIT
    API-->>C: 200 {order: CANCELLED, refund_due_paise}
```

### Failure cases (each has a test)
| Case | Answer | Written |
|---|---|---|
| Not PENDING (confirmed, cancelled) | 409 ORDER_NOT_MODIFIABLE / ORDER_NOT_CANCELLABLE | nothing |
| The order's payment is still pending (only the saga knows the id) | 409 (not 404) | nothing |
| Stale `expected_order_version` / a concurrent modify won | 409 STALE_VERSION | nothing |
| Past `ORDER_MODIFY_WINDOW_S` from `pending_at` | 409 ORDER_MODIFY_WINDOW_CLOSED (cancel still allowed) | nothing |
| `ORDER_MAX_MODIFICATIONS` reached | 409 ORDER_MODIFY_LIMIT_REACHED | nothing |
| An untouched line became unavailable / address not serviceable / below the zone minimum | 422 ORDER_BLOCKED (issues listed, `data.pricing`) | nothing |
| The coupon no longer applies | 409 COUPON_NO_LONGER_APPLIES with `current` and `after_dropping_coupon` | nothing; resend with `drop_coupon=true` |
| Paid ONLINE order would cost more than paid | 409 ORDER_TOTAL_INCREASE ("cancel and reorder") | nothing |
| COD above `COD_MAX_ORDER_PAISE` | 422 COD_LIMIT_EXCEEDED | nothing |
| Hash is not the previewed one | 409 PRICE_CHANGED (`data.pricing_hash`) | nothing |
| Stock cannot hold an increase (Phase 8) | 409 OUT_OF_STOCK | nothing (tested with a failing fake) |
| Same key + same body again (20 at once) | the stored answer, byte-identical | once |
| Same key on another body / operation / order | 409 IDEMPOTENCY_KEY_REUSED | nothing |
| Process killed (SIGKILL) before / after COMMIT | before: nothing exists, the same key applies it once; after: all of it | all-or-nothing |
| The outlet confirms at the same moment | whichever is second sees the first (compare-and-set) | consistent |

## 1c. Real payments and refunds (6a)

ADR 0026 (families, Razorpay adapter, webhooks, verification), ADR 0027 (refunds).

### Sequence: Razorpay payment -> signed webhook -> order
```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as API (checkout / webhook)
    participant RZ as Razorpay
    participant PG as Postgres
    participant K as Kafka + checkout-payments
    C->>API: POST /checkout (ONLINE)
    API->>RZ: GET /orders?receipt=<key> (reuse) else POST /orders (payment_capture=1)
    API-->>C: 202 {pay_url: ...?order_id=order_x}
    C->>RZ: pays on Checkout
    RZ->>API: POST /webhooks/payments/razorpay (X-Razorpay-Signature, X-Razorpay-Event-Id)
    API->>API: HMAC(raw body) with current | previous secret; created_at within 48 h
    API->>PG: INSERT event id ON CONFLICT DO NOTHING + record_notification (outbox), ONE transaction
    API-->>RZ: 200 accepted (a repeat: 200 duplicate)
    K->>PG: saga PAYMENT_CAPTURED -> order placed (unchanged since 5b-2)
    C->>API: POST /payments/razorpay/verify (signature) -> API asks RZ -> same record (no wait for the webhook)
```

### Sequence: refund
```mermaid
sequenceDiagram
    autonumber
    participant J as payments.refunds job
    participant PG as Postgres
    participant GW as Gateway (Razorpay / mock)
    J->>PG: orders WHERE refund_due_paise > 0 (partial index); per order: FOR UPDATE, INSERT refund (key order:v<version>), refunds_issued += due, COMMIT
    J->>PG: claim REQUESTED refunds FOR UPDATE SKIP LOCKED -> PROCESSING, COMMIT
    J->>GW: refund(key, ref, amount)  (no transaction open; the key finds an existing refund)
    GW-->>J: PROCESSED | PENDING | FAILED
    J->>PG: order -> intent -> refund locks: SUCCEEDED (+ REFUNDED status) | wait | FAILED (owed again)
```

### Failure cases (each has a test)
| Case | Result |
|---|---|
| Webhook with a bad / retired-secret signature | 401, nothing written |
| Webhook signed with the previous secret (rotation) | accepted |
| Same webhook event again | 200 duplicate, applied once |
| Webhook older than 48 h / without an event id | 400, nothing written |
| Checkout signature valid but nothing captured | 200 `capture_recorded=false` (the provider decides) |
| Webhook never arrives | Checkout verify, timeout reconciliation, or admin verify |
| Refund worker killed after the provider answered | re-issued after the claim timeout: the SAME provider refund |
| 5 refund workers at once | each refund issued once |
| Provider down | retried next run |
| Provider fails the refund | owed again, retried on a new row, blocked + paged after 3 |

## 1d. Paying with the wallet (6b)

ADR 0028. The wallet part is decided at pricing; the WALLET step debits it under the wallet row lock (last lock).

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as CheckoutFacade
    participant SR as CheckoutSagaRunner
    participant PG as Postgres
    C->>API: POST /checkout {payment_method: ONLINE, use_wallet: true}
    API->>PG: price; wallet balance (no lock) -> wallet part = min(balance, payable)
    API->>PG: INSERT saga (wallet_paise) + key
    SR->>PG: PRICED -> STOCK_RESERVED -> COUPON_RESERVED
    SR->>PG: COUPON_RESERVED -> WALLET_DEBITED: wallet row FOR UPDATE, entry ORDER_PAYMENT (-part), balance, COMMIT
    SR->>PG: WALLET_DEBITED -> PAYMENT_PENDING: intent for payable - part (COD / WALLET: place the order)
    Note over SR,PG: declined / timed out -> COMPENSATING: coupon + stock released, ORDER_PAYMENT_REVERSAL (+part)
```

| Case | Result (each tested) |
|---|---|
| WALLET with enough | WALLET / CAPTURED order, one ORDER_PAYMENT entry |
| WALLET without enough | 409 INSUFFICIENT_WALLET_BALANCE, nothing written |
| Spent between pricing and the debit | compensated INSUFFICIENT_WALLET_BALANCE |
| Card declined after the debit | the reversal gives the wallet part back |
| Crash right after the debit's commit | the same key resumes; one debit |
| Cancel: default / `refund_to_wallet` | gateway part to the provider + wallet part to the wallet / all to the wallet |

## 1e. The outlet and the kitchen (7a)

ADR 0029. The outlet accepts; the kitchen works from tickets; the order follows its tickets.

```mermaid
sequenceDiagram
    autonumber
    participant S as Staff (outlet)
    participant API as OutletOrderService
    participant PG as Postgres
    participant K as kitchen-kot consumer
    participant CH as Chef
    S->>API: POST /outlets/{o}/orders/{id}/accept
    API->>PG: order FOR UPDATE -> CAS PENDING -> CONFIRMED + status log + outbox OrderConfirmed + audit, COMMIT
    PG-->>K: OrderConfirmed (outbox -> Kafka)
    K->>PG: marker + order FOR UPDATE (still CONFIRMED?) -> route lines -> per station: advisory lock, max+1, INSERT KOT (+ chef by strategy) + KotCreated, COMMIT
    CH->>PG: POST .../kots/claim: FOR UPDATE SKIP LOCKED LIMIT 1 -> chef_id (if not auto-assigned)
    CH->>PG: start: order FOR UPDATE -> kot FOR UPDATE -> CAS QUEUED -> IN_PROGRESS -> order CONFIRMED -> PREPARING
    CH->>PG: done (last open ticket): CAS -> DONE -> order PREPARING -> READY
    S->>API: POST .../status {to: DELIVERED} (counter / own fleet until riders, Phase 9)
    Note over API,PG: reject (PENDING) / staff cancel (CONFIRMED, PREPARING): stock + coupon back, refund due = all captured, open KOTs VOID; the refund job pays it back
```

| Case | Result (each tested) |
|---|---|
| Customer cancels while staff accepts | exactly one wins (200 + 409) |
| Customer modifies while staff accepts | the modify lands BEFORE the confirmation, or 409 ORDER_NOT_MODIFIABLE |
| Nobody accepts within ORDER_ACCEPT_TIMEOUT_S | the job rejects it (ACCEPT_TIMEOUT, SYSTEM); an accept racing the job: one wins |
| Reject of a paid ONLINE order with a coupon | coupon use released (ORDER_REJECTED), refund job pays everything back; status stays REJECTED, payment REFUNDED |
| OrderConfirmed delivered twice / without its marker / after a cancel | nothing more created / nothing created |
| A category routed to a station the outlet lacks | the ticket goes to MAIN |
| Two chefs claim at once (24 claims, 12 tickets) | 12 claimed, each once |
| Creators race, some roll back | numbers 1..n, no gap, no duplicate |
| Staff cancel while a chef finishes | VOID + CANCELLED, or DONE + READY (cancel 409); never a deadlock |
| Assign -> undo -> undo again / undo after the ticket moved on | chef restored / 409 COMMAND_NOT_UNDOABLE / 409 |

## 1f. Live screens (7b)

ADR 0030. The kitchen display and the customer's order page update live, across API processes.

```mermaid
sequenceDiagram
    autonumber
    participant S as KDS screen
    participant A as API process A
    participant B as API process B
    participant K as Kafka
    participant R as live-relay
    participant X as Redis pub/sub
    S->>A: WS .../kitchen/stream ; {"type":"auth","token":...}
    A->>A: guard + kot:read at the outlet ; register socket
    A-->>S: snapshot (open tickets + lines + station load) from Postgres
    Note over B: a chef starts a ticket through B (order -> ticket -> station lock)
    B->>K: outbox KotStarted (version 2)
    K->>R: KotStarted
    R->>X: PUBLISH food:{env}:live:kitchen:{outlet}
    X-->>A: (A and every other API process)
    A-->>S: {"type":"event","event":"KotStarted","version":2,...} (dropped if not newer)
    Note over A,S: every 60 s (5 s while Redis is down): a fresh snapshot ; token re-checked ; ping
```

| Case | Result (each tested) |
|---|---|
| Screens on two API processes, the chef on one | both get the event |
| The relay delivers twice / an older frame arrives | dropped (versions) |
| Redis subscription lost | `degraded`, then 5 s snapshots show the change |
| No auth frame / bad frame / bad token / customer token / other outlet / unknown outlet | 4408 / 4400 / 4401 / 4401 / 4403 / 4404 |
| A foreign browser Origin | handshake refused (403) |
| Logout while watching | closed 4001 within the re-check interval |
| 3rd socket of one user (cap 2) / a slow client | 1013 |
| A customer watching someone else's order | 4404 |
| Two chefs racing for the last capacity slot | one starts, one 409 STATION_AT_CAPACITY |
| Kitchen marks a dish sold out | carts refuse it at once (409 PRODUCT_UNAVAILABLE); PENDING orders containing it are listed |

## 1g. A counter sale (7c-1)

ADR 0031. A cashier builds a bill with undoable Commands and sends it to the kitchen as a POS order.

```mermaid
sequenceDiagram
    autonumber
    participant C as Cashier
    participant API as PosService
    participant PG as Postgres
    participant K as kitchen-kot consumer
    C->>API: POST /pos/shifts {opening_float}
    API->>PG: INSERT pos_shifts (partial UNIQUE: one open per cashier) + audit
    C->>API: POST /pos/bills {TAKEAWAY}
    loop each change (AddItem / ChangeQty / RemoveItem / ApplyDiscount / Hold / Resume / undo)
        C->>API: command (+ expected_version)
        API->>PG: bill FOR UPDATE -> execute -> bill version +1 -> command_log + audit, COMMIT
    end
    C->>API: POST /pos/bills/{id}/send
    API->>PG: price (counter context) -> OrderDirector.build_pos_order -> order CONFIRMED + lines + log + OrderConfirmed + bill SENT, COMMIT
    PG-->>K: OrderConfirmed (outbox -> Kafka)
    K->>PG: KOTs per station (7a)
```

| Case | Result (each tested) |
|---|---|
| No open shift | 409 POS_SHIFT_REQUIRED |
| The same item added again | its line's quantity adds up |
| A stale screen (even after a line-only change) | 409 STALE_VERSION |
| Undo x4 after add, add, change, remove | each step back, the removed line with its own number; then 409 |
| Discount above 20 % / by a chef / void by a cashier | 403 POS_DISCOUNT_LIMIT / 403 / 403 |
| A held bill resumed by another cashier | moves to their shift |
| An item sold out after it was added | `available=false`, send 422 POS_BILL_BLOCKED |
| Send twice (sequential or concurrent) | the same order |
| Void a sent bill / once the food is READY | order CANCELLED + tickets VOID / 409 |
| 20 concurrent adds from two terminals | every add counted |

## 1h. Paying at the counter, the GST invoice, closing the drawer (7c-2)

ADR 0032. A sent bill is paid with one or more tenders; the payment that settles it issues the invoice; the shift
closes with the counted cash and a frozen Z-report. Online orders are invoiced at DELIVERED by a consumer.

```mermaid
sequenceDiagram
    autonumber
    participant C as Cashier
    participant Cu as Customer
    participant API as PosPayments
    participant PG as Postgres
    participant GW as Gateway (mock)
    C->>API: POST /bills/{id}/payments {CARD, 20000, reference}
    API->>PG: bill FOR UPDATE, shift FOR SHARE, order FOR UPDATE, due check, INSERT pos_payments (CAPTURED), COMMIT
    C->>API: POST /bills/{id}/payments/wallet-code {phone, 15000}
    API-->>Cu: SMS "<code> approves Rs 150.00 at <outlet>" (after COMMIT)
    Cu->>C: reads the code out
    C->>API: POST /bills/{id}/payments {WALLET, 15000, phone, code}
    API->>PG: verify code (bound to bill + amount) -> locks -> ledger ORDER_PAYMENT (wallet row) -> INSERT, COMMIT
    C->>API: POST /bills/{id}/payments {UPI}
    API->>GW: create_intent(pos:<payment id>)
    API->>PG: INSERT pos_payments (PENDING, pay_url), COMMIT
    Cu->>GW: pays the QR
    C->>API: POST /bills/{id}/payments/{pid}/check
    API->>GW: status -> CAPTURED
    API->>PG: payment CAPTURED -> settled: bill PAID, order CAPTURED (SPLIT) -> advisory INVOICE_NUMBER -> max(seq)+1 -> INSERT invoices, COMMIT
    C->>API: POST /shifts/{id}/close {counted_cash}
    API->>PG: shift FOR UPDATE -> blockers? -> 3 aggregates -> Z-report frozen on the shift, COMMIT
```

| Case | Result (each tested) |
|---|---|
| Pay an OPEN bill | 409 POS_BILL_NOT_PAYABLE (send first) |
| Card 200 then cash with Rs 50 extra | PAID, SPLIT, change 5000; the drawer keeps the amount, not the tendered cash |
| More than due / change on a part payment / a card number as reference | 422 |
| The same client key again / with another amount | the same payment / 409 IDEMPOTENCY_KEY_REUSED |
| Second UPI while one is pending / void while pending | 409 POS_PAYMENT_PENDING / 409 POS_BILL_HAS_PAYMENTS |
| Cancel a QR the customer already paid | the payment counts (CAPTURED), the bill PAID |
| Wallet: wrong code / code for another amount / not enough balance | 400 OTP_INVALID / 400 / 409 (the code stays usable) |
| Close with an open or unpaid bill or a pending QR | 409 POS_SHIFT_NOT_CLEAR (counts in the detail) |
| Close short by more than Rs 100 without a reason | 422 POS_VARIANCE_REASON_REQUIRED |
| Online order DELIVERED, event delivered twice | one invoice; the customer sees it, another customer 404 |
| Eight tills settle at once | invoice seq 1..8, no gap |

### Benchmark (5b-1, local Docker Postgres 15, M-series Mac)
| Measure | Value |
|---|---|
| Statements per checkout, no coupon | **32**, the same for 1 and 10 lines (no N+1: lines are one multi-row INSERT) |
| Statements per checkout, with coupon | **50**, the same for 1 and 10 lines |
| Statements per replay (same key) | **1** |
| 50 concurrent buyers, coupon limit 10 | 10 orders, 40 COUPON_LIMIT_REACHED, 0 deadlocks, 0 transient retries (whole test incl. setting up 50 buyers: 4.5 s) |
| Same race with the old lock order (mutation) | 44 deadlocks, 738 COUPON_BUSY retries, only 6 orders before client retries ran out |

### Benchmark (5b-2: real stack, 200 customers, concurrency 20; details in docs/PERFORMANCE.md)
| Flow | p50 | p95 | p99 | Throughput |
|---|---|---|---|---|
| COD -> 201 | 237 ms | 432 ms | 494 ms | 76 /s |
| ONLINE -> 202 | 196 ms | 442 ms | 501 ms | 86 /s |
| ONLINE pay -> order placed (outbox -> Kafka -> worker) | 489 ms | 696 ms | 778 ms | |

| Statements | COD | COD + coupon | ONLINE | ONLINE + coupon | replay (COD done) | replay (ONLINE pending) |
|---|---|---|---|---|---|---|
| per request, same for 1 and 10 lines | 32 | 50 | 23 | 33 | 1 | 7 |

Live trace (Jaeger): ONE ONLINE checkout = one trace of 91 spans over 3 processes. **food-api:** the checkout,
the Redis lock, `payment.create_intent`, the SQL. **food-outbox-publisher:** the payment event's and `OrderPlaced`'s
publish + Kafka send. **food-payments-worker:** Kafka receive, `process`, the placement's SQL.


## 2. Dispatch (9a)

ADR 0040. A DELIVERY order gets a delivery when the kitchen starts it; one rider at a time is offered it; the rider's
pickup and the customer's code move the order. Tracking (WebSocket, ping history) is 9b.

```mermaid
sequenceDiagram
    participant K as Kitchen / staff
    participant O as Orders (state machine)
    participant C as delivery-dispatch consumer
    participant L as Dispatch loop (delivery worker, N replicas)
    participant R as Rider app
    participant U as Customer
    K->>O: order -> PREPARING (OrderStatusChanged via outbox / Kafka)
    O-->>C: OrderStatusChanged(PREPARING)
    C->>C: LOCK order; DELIVERY + no delivery yet -> delivery UNASSIGNED (cod_due_paise)
    loop every 2 s
        L->>L: expire overdue offers (delivery SKIP LOCKED -> offer) -> UNASSIGNED
        L->>L: next UNASSIGNED FOR UPDATE SKIP LOCKED; strategy picks a rider (NEAREST: KNN on GiST)
        L->>L: offer (30 s, DB clock; partial UNIQUE per delivery / per rider) -> OFFERED
    end
    R->>L: GET /rider/offers -> POST accept (LOCK delivery -> offer -> rider: capacity) -> ACCEPTED
    K->>O: order -> READY
    R->>O: POST pickup (LOCK order -> delivery) -> PICKED_UP, order OUT_FOR_DELIVERY
    U->>U: GET /orders/{id}: delivery.code (4 digits, derived, only while PICKED_UP)
    R->>O: POST deliver {code} -> DELIVERED, order DELIVERED (-> invoice), rider slot back
```

### Failure cases (each has a test)
| Case | Outcome |
|---|---|
| Duplicate / late OrderStatusChanged | one delivery per order (decided under the order lock) |
| Two / three dispatch loops at once | no delivery offered twice, no rider with two offers |
| Rider rejects, or lets the offer expire | next rider; never asked again for it (a WITHDRAWN offer does not count) |
| Accept racing the expiry | whoever locks the delivery first decides; consistent either way |
| Rider accepts while a dispatcher assigns someone else | exactly one wins |
| Three assigns into a rider with 2 slots | exactly 2 (rider row lock + CHECK) |
| Order cancelled before pickup (racing an accept) | delivery CANCELLED, offer withdrawn, slot freed: always |
| Wrong code x5 | locked; a dispatcher confirms the handover (audited) |
| Delivery fails | order FAILED_DELIVERY; a reattempt is a NEW delivery with a new code |
| Staff hand-move to DELIVERED during a rider leg | 409 DELIVERY_IN_PROGRESS |
| Stale GPS / out-of-order ping / future timestamp | not offered / ignored / 422 |

### Statement counts (pinned, `test_delivery_queries.py`, fixed for 1 and 6 riders)
| Route | Statements |
|---|---|
| PUT /rider/position | 5 (9b-1: + the history row) |
| POST /rider/locations (1 or 50 fixes) | 5 (9b-2: also with deliveries in hand: the held-delivery join adds rows, not statements) |
| GET /rider/offers | 3 |
| POST accept | 12 (9c-1: 13 for a COD delivery: the in-flight COD sum) |
| POST pickup | 12 |
| POST deliver | 14 (9c-1: 15 for a COD delivery: the collection row) |
| GET dispatcher board / riders | 2 / 2 |
| Customer GET /orders/{id} | 4 (+1 for the delivery view) |

Candidate search EXPLAIN (5,000 riders): 0.28 ms on GiST + KNN; the geohash pre-filter does not beat it (ADR 0040).

## 2b. COD cash: from the door to the drawer (9c-1)

ADR 0043. The cash is on the books the moment the customer's code is accepted; it stays the rider's until a cashier
counts it into their open drawer; the drawer's Z-report shows it as its own line.

```mermaid
sequenceDiagram
    participant R as Rider app
    participant H as handover.deliver
    participant P as payments.capture
    participant DB as Postgres
    participant Q as Cashier (POS)
    participant D as RiderCashDesk

    R->>H: POST /rider/deliveries/{id}/deliver {code}
    H->>DB: LOCK order -> delivery (FOR UPDATE)
    H->>DB: delivery -> DELIVERED; LOCK rider; slot back
    H->>P: capture_values(order, cod_due)  (PENDING -> CAPTURED, captured += cod)
    H->>DB: INSERT rider_cash_ledger COLLECTION (+cod, HELD, proof CODE)
    H->>DB: UPDATE riders (slot, cash_in_hand += cod, held_since if 0 -> >0)
    H->>DB: UPDATE orders (DELIVERED + payment CAPTURED: ONE statement) + outbox
    DB-->>R: 200 (cash now in GET /rider/cash)
    Note over R,Q: later, at the outlet counter (the shift may already be over)
    Q->>D: POST /outlets/{o}/riders/{r}/cash/deposits {counted, expected, SETTLE} + Idempotency-Key
    D->>DB: LOCK rider; the key (replay?); four eyes
    D->>DB: the cashier's OPEN pos_shift FOR SHARE
    D->>D: expected == cash_in_hand? (else 409 + current balance)
    D->>DB: INSERT DEPOSIT (-counted) [+ VARIANCE counted - balance]
    D->>DB: UPDATE HELD collections -> DEPOSITED (settled_by)
    D->>DB: UPDATE riders (cash 0, shortfall += short, held_since NULL)
    D->>DB: INSERT pos_cash_movements RIDER_CASH_DEPOSIT (+counted)
    D->>DB: INSERT key, outbox (RiderCashDeposited [+ RiderCashVariance]), audit; COMMIT
    D-->>Q: 200 {cash_in_hand 0, variance, needs_review}
    Note over Q,DB: Z-report: rider cash is its own drawer line; expected cash includes it; sales do not
```

| Step | Statements |
|---|---|
| POST deliver (COD) | 15 (prepaid 14) |
| POST deposit PARTIAL / SETTLE / SETTLE with a variance | 12 / 13 / 14 |
| A replay of the same key | 3 |
| GET /rider/cash | 4 |
| GET /outlets/{o}/rider-cash | 3 (the page + the separate totals) |

## 3. Inventory (8a)

ADR 0033. An order holds its ingredients when it is taken and consumes them, batch by batch (FEFO / FIFO), when cooking
starts.

```mermaid
sequenceDiagram
    autonumber
    participant B as Buyer / cashier
    participant API as Checkout saga / POS send
    participant PG as Postgres
    participant K as Kitchen (manager / chef)
    participant D as inventory-deduct consumer
    B->>API: checkout (or send a bill)
    API->>PG: recipes of the lines (ONE statement)
    API->>PG: stock rows FOR UPDATE (item-id order) -> available >= needed? -> hold + lines + ledger HOLD (+ StockLow once)
    Note over API,PG: not enough -> OUT_OF_STOCK (nothing held)
    K->>PG: order -> PREPARING (+ OrderStatusChanged, outbox)
    PG-->>D: OrderStatusChanged (Kafka)
    D->>PG: hold FOR UPDATE (HELD?) -> stock rows FOR UPDATE -> batches by the item's rule -> on_hand and reserved down, ledger CONSUME per batch, hold CONSUMED
```

| Case | Result (each tested) |
|---|---|
| 100 buyers, 10 portions in stock | exactly 10 orders, 90 OUT_OF_STOCK, reserved = 10 portions |
| Two dishes listing two ingredients in opposite orders, 30 at once | all held, no deadlock |
| Cooking starts; the event is delivered twice | consumed once (FEFO: the batch expiring first, then the next) |
| Modify up beyond what is left / down | 409 OUT_OF_STOCK / the hold shrinks |
| Cancel before cooking / after cooking (consumer not run yet) | released / consumed (the consumer then finds it spent) |
| A counter bill needing more than is left / voided after send | 409 OUT_OF_STOCK / released |
| A combo | its components' recipes, unless it has its own |
| Available drops below the reorder level, twice in a row | ONE StockLow; re-armed when stock is back above |
| An adjustment below what orders hold | 409 STOCK_BELOW_RESERVED |
| After every scenario | the ledger replays to the stock row, the batches add up to on_hand, held lines to reserved |

| Statements (pinned) | Value |
|---|---|
| COD checkout, 2 tracked ingredients, 1 line / 8 lines | 40 / 40 |
| Each extra distinct ingredient | +1 (its stock row's UPDATE) |
| Untracked checkout / modify / cancel / counter send | +1 / +2 / +1 / +1 over 7c |

### 3b. Goods in (8b-1)

ADR 0034. Stock arrives through purchase orders: raised by the outlet's inventory manager, approved by someone else,
received as costed, dated batches that FEFO / FIFO then use like any other.

```mermaid
sequenceDiagram
    participant IM as Inventory manager
    participant OM as Outlet manager
    participant API
    participant PG as Postgres
    IM->>API: POST purchase-orders (DRAFT, per pack) -> submit
    OM->>API: approve (never the creator / submitter: 403 + CHECK four_eyes)
    IM->>API: POST receipts (Idempotency-Key)
    API->>PG: order FOR UPDATE -> key re-check -> outstanding? expiry? -> stock rows FOR UPDATE (item-id order)
    API->>PG: receipt + per line: batch (cost) + ledger GRN; order PARTIALLY_RECEIVED / RECEIVED; supplier price; StockLow re-arm; GoodsReceived (outbox); audit
```

| Case | Result (each tested) |
|---|---|
| The requester approves (or the creator, or head office its own) | 403 PURCHASE_SELF_APPROVAL; the DB CHECK refuses it too |
| Receive into a DRAFT / REJECTED / RECEIVED order | 409 INVALID_STATE_TRANSITION |
| More than outstanding / FEFO without a use-by date / already expired | 409 GRN_OVER_RECEIPT / 422 GRN_INVALID |
| Six deliveries of 3 packs at once on 5 ordered | one received, five 409 |
| The same Idempotency-Key six times at once | one receipt, five `replayed: true`, one audit row |
| A delivery racing 30 checkouts on the same ingredient | no deadlock; 10-20 orders; the books agree |
| Charged more than ordered | the batch costed at the actual price; the variance shown |
| After every scenario | batch costs = receipt lines; one GRN ledger row per batch; the 8a books |

| Statements (pinned) | Value |
|---|---|
| A one-line receipt / each extra item / a replay | 23 / +1 / 3 |
| An order with its lines / the list / the suggestions | 3 / 2 / 2 |

### 3d. Stock counts (8c-1)

ADR 0036. A blind physical count; posting applies counted - system-when-counted to today's stock.

```mermaid
sequenceDiagram
    participant C as Counter(s)
    participant R as Reviewer
    participant API
    participant DB as Postgres
    C->>API: POST /counts (full or chosen items)
    API->>DB: INSERT count (partial UNIQUE: one live per outlet) + lines
    C->>API: PUT /counts/{id}/lines (blind)
    API->>DB: count FOR SHARE; ONE UPDATE lines FROM (VALUES) SET counted, system = on_hand now
    Note over C,DB: the kitchen keeps cooking: stock moves while people count
    C->>API: POST /submit
    API->>DB: count FOR UPDATE (waits for counters); all counted?
    R->>API: POST /post
    API->>DB: count FOR UPDATE; stock rows FOR UPDATE (item-id order)
    API->>DB: loss: COUNT_OUT by FEFO / FIFO at cost; gain: COUNT batch at shelf cost
    API->>API: above Rs 2,000 or unknown cost and R opened / counted / submitted? 403, roll back
    API->>DB: line results, StockLow?, StockCounted (outbox), audit: ONE commit
```

| Case | Result (each tested) |
|---|---|
| Chicken counted 9.5 kg of 10, then 1 kg wasted before posting | 8.5 kg: the waste is kept, 500 g missing at Rs 125 (FEFO batch cost) |
| 200 g rice and 500 g salt (never stocked) found | rice COUNT batch at shelf cost (Rs 12); salt has no cost: four eyes, the opener, a counter and the submitter refused, head office posts |
| 4.1 kg lost (Rs 2,050) | the counter is refused 403; a second inventory manager posts |
| The count would leave less than 3 held portions | 409 STOCK_BELOW_RESERVED naming the item |
| Post racing 15 checkouts / posted 4x / opened 6x / recounts racing submit | consistent books, once, one live count, no line after submit |

| Statements (pinned) | Value |
|---|---|
| Open / record (any number of lines) / submit / cancel | 12 / 8 / 10 / 9 |
| Post (1 losing item; lose + find + lose) | 19 / 25 |
| Read a count / the list | 3 / 2 |

### 3f. Sold out from stock (8c-3a)

ADR 0038. One SQL rule; the menu overlay, add-to-cart, the cart and checkout's hold all call it.

```mermaid
sequenceDiagram
    participant C as Customer
    participant API
    participant R as Redis (catalog cache)
    participant DB as Postgres
    C->>API: GET /outlets/{id}/products
    API->>R: cached page (manual flags only)
    API->>DB: ONE statement: variant_portions(outlet, every variant on the page) + outlet open state
    API-->>C: availability {available, reason: MANUAL / OUT_OF_STOCK / OUTLET_CLOSED}
    C->>API: POST /cart/items {qty: 5}
    API->>DB: orderable + variant_portions + qty in cart (ONE statement)
    API-->>C: 409 OUT_OF_STOCK {max_line_qty: min(3, 10), current_line_qty: 0}  (per-line courtesy check)
    C->>API: POST /checkout
    API->>DB: priced cart: cart_shortage folded into the line statement
    API->>DB: stock rows FOR UPDATE; THEN stock_shortage (a new snapshot)  (authoritative)
```

| Case | Result (each tested) |
|---|---|
| 299 g rice for a 300 g dish / 300 g | OUT_OF_STOCK / available (free == need) |
| Rice plenty, salt 0 | OUT_OF_STOCK (the scarcest decides) |
| Combo of a 100 g and a 200 g chicken dish, 299 g | both components available, the combo OUT_OF_STOCK (300 g together) |
| Kitchen switch off + no stock / outlet closed | MANUAL / OUTLET_CLOSED (`is_available` keeps manual AND stock) |
| Add 5 of 3 / 2 in the cart + 2 / raise 2 -> 4 / 15 makeable, add 16 | 409 max 3 / 409 / 409 max 3 / 409 max 10 (capped) |
| The shelf empties under a cart | the line stays, UNAVAILABLE OUT_OF_STOCK; lowering allowed; checkout 409 OUT_OF_STOCK |
| The last portion sold, menu cached | X-Cache HIT and OUT_OF_STOCK at once |
| 6 scenarios x {1, 3} units; 60 random recipes / stock / holds | menu, add, cart line, hold agree |
| One portion, two checkouts at once | one 201, one 409 OUT_OF_STOCK, menu sold out |

| Statements (pinned, same for 5 and 200 variants) | Before / after |
|---|---|
| Product list miss / hit, detail hit | 3 / 0, 0 -> 4 / 1, 1 (the overlay) |
| Add-to-cart / GET /cart | 9 / 3 -> 9 / 3 (folded) |
| Tracked checkout | 40 -> 41 (free read after the lock) |

### 3g. The menu overlay cache (8c-3b, flag `menu.stock_overlay_cache`, default OFF)

ADR 0039. Only sold-out ids per outlet are cached; writers bump after commit when stock crosses a per-unit need.

```mermaid
sequenceDiagram
    participant C as Customer
    participant API
    participant R as Redis
    participant DB as Postgres
    participant W as Writer (checkout hold / adjust / GRN / ...)
    C->>API: GET /outlets/{id}/products
    API->>R: Lua: versions (overlay global + outlet, catalog global + outlet) + GET entry under them
    alt hit
        R-->>API: sold-out ids + opening inputs (0 DB statements; open now computed here)
    else miss
        API->>DB: ONE statement: every stock-dependent variant at the outlet
        API->>R: SET entry under the versions read FIRST (skipped if they moved)
    end
    API-->>C: availability {available, reason}
    W->>DB: lock stock rows -> stock_moves / stock_crossed (crossed a threshold?) -> writes -> COMMIT
    W->>R: after COMMIT only: INCR the outlet's overlay version (a recipe edit: the global one)
    Note over R: the old entry is unreachable at once; TTL 30 s bounds a lost bump
```

### 3e. Expired stock, the expiry watch, the morning digest, valuation (8c-2)

ADR 0037. Part 0: expired stock is never sold; the expiry watch only alerts (a person writes stock off).

```mermaid
sequenceDiagram
    participant S as Scheduler (leader)
    participant DB as Postgres
    participant O as Outbox -> Kafka
    participant K as Checkout / kitchen
    K->>DB: stock rows FOR UPDATE + expired qty (inventory_batch_expired, same statement)
    K->>K: hold needs on_hand - expired - reserved; cooking takes usable batches first
    S->>DB: hourly: WITH cand AS (... FOR UPDATE SKIP LOCKED LIMIT 500) UPDATE stage = target WHERE stage < target RETURNING
    S->>O: BatchesExpiring per (outlet, stage), <= 200 entries, SAME transaction
    Note over S,DB: a batch a deduction is writing is skipped, alerted next run
    S->>DB: hourly per outlet past 08:00 local: suggestions(); INSERT digest_run ON CONFLICT DO NOTHING
    S->>O: LowStockDigest (only if a row was inserted and something is low)
```

| Case | Result (each tested) |
|---|---|
| 150 g expired + 250 g usable chicken, 2 portions sold | cooked from the usable batch only; then 50 g usable left: the next portion is OUT_OF_STOCK |
| 200 g held while usable, the batch expires before cooking | 100 g from the usable batch first, 100 g from the expired one (metric + alert) |
| Transfer 300 g with 500 g expired + 200 g usable | 409; 200 g travels, from the usable batch |
| Milk due today, then the outlet's date moves on | SOON once, then EXPIRED once; reruns emit nothing |
| Expired before any run / consumed to 0 / use-by corrected / transferred | straight to EXPIRED / never / NONE + re-alerted / NONE at the destination |
| Kiritimati vs Pago Pago, same date, same instant | EXPIRED vs SOON |
| A batch row held FOR UPDATE | the job finishes at once, skips it, the next run alerts it |
| 20 concurrent watches / 10 concurrent digests | each (batch, stage) once / one digest |
| Valuation with expired and uncosted stock, injected drift | items = sum of batches, totals = sum of items (full set), expired apart; unbatched_qty 7, verify exit 1, gauge 1 |

| Statements (pinned) | Value |
|---|---|
| Valuation (1 item / 500 items) | 4 / 4 |
| Head-office summary (1 / 2 outlets) | 2 / 2 |
| Set reorder + par level / suggestions | 9 / 2 |
| Checkout, holds, cooking (8a-8c-1 pins) | unchanged (the expired qty rides in the locking statement) |

### 3c. Wastage and transfers (8b-2)

ADR 0035. Stock leaves an outlet as wastage (valued at cost) or as a transfer that carries each batch's use-by date,
arrival and cost share to the other outlet.

| Case | Result (each tested) |
|---|---|
| Waste by the rule / from the expired batch by name | the right batches, valued at cost; uncosted stock counted apart |
| Waste more than is free (orders hold the rest) | 409 STOCK_BELOW_RESERVED |
| Send 7 kg from batches of 6 + 4 kg | portions (6 kg, its use-by, Rs 1500) + (1 kg, Rs 300); the destination gets the same |
| 3 kg of 8 kg missing on arrival | the latest-expiring stock is what is short; Rs 850 TRANSIT_LOSS of the source; value conserved |
| Cancel in transit | everything back in its original batches |
| Receive racing cancel | exactly one wins |
| Wastage / dispatch racing 15 checkouts on 10 portions | nothing held is taken; no deadlock |

| Statements (pinned) | Value |
|---|---|
| Wastage | 13 + 1 per batch touched |
| Dispatch (1 / 3 items, 3 batches each) / replay | 24 / 34 / 5 |
| Receive / cancel (1 / 3 items) | 22 / 23, 18 / 22 |
