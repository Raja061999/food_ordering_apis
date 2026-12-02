# Concurrency

> **Status:** primitives in place (1b); the concurrent tests from SPEC 2.7 land with their features
> (Phases 5-8).

## Isolation level
READ COMMITTED (Postgres default) + **explicit** locks where an invariant needs them. SERIALIZABLE would also be
correct but turns contention into retries everywhere; explicit locks make the contended points visible and cheap
elsewhere. ADR to follow (Phase 5).

## Primitives (`app/core/locks.py`, `app/common/base/*`)

| Need | Primitive | Where |
|---|---|---|
| Row-level invariant (wallet, stock, coupon count, order status) | `SELECT ... FOR UPDATE` via `BaseRepository.get(..., for_update=True)`; lock rows in **id ASC** order | Phases 5-8 |
| Work queue without double-claim (outbox, KOT pickup, rider queue) | `FOR UPDATE SKIP LOCKED` | Phases 4, 7, 9 |
| Rarely-conflicting edits (inventory, price, menu) | `OptimisticLockMixin` (`version` column, `StaleDataError`) + `@retry_on_conflict` | Phase 8 |
| Gap-free sequences (invoice no. per outlet/FY, KOT no. per outlet/day) | `advisory_xact_lock(session, AdvisoryNamespace.X, key)`, released at COMMIT/ROLLBACK | Phases 6-7 |
| Cross-process mutex without a DB transaction (one checkout per user, scheduler leader) | `RedisLock` (SET NX PX + token, Lua compare-and-delete release, Lua extend, optional auto-extend) | Phases 4-5 |
| Duplicate submits | `Idempotency-Key` store | Phase 5 |
| Concurrent refresh of one token | single conditional `UPDATE auth_sessions SET used_at=now() WHERE hash=:h AND used_at IS NULL ... RETURNING`: Postgres re-checks the predicate for waiters after the winner commits, so exactly one wins | Implemented (2a), tested with 10 parallel refreshes |
| Parallel OTP guesses | `SELECT ... FOR UPDATE` on the code row; the failed attempt is committed before the error | Implemented (2a), tested with 10 parallel guesses |
| Duplicate sign-up | partial unique indexes on phone/email; IntegrityError -> 409 | Implemented (2a) |
| Two admins removing "the other" last SUPER_ADMIN at once | `pg_advisory_xact_lock(RBAC_SUPER_ADMINS)` before counting active super admins; tested concurrently (one remains) | Implemented (2b) |
| Permission cache fill racing an invalidation | payload stamped with the global + user versions read BEFORE the DB load; a later INCR makes it mismatch forever (no stale fill) | Implemented (2b), unit-tested |
| Duplicate role assignment / override | `UNIQUE ... NULLS NOT DISTINCT` (global = NULL outlet counts as a value) -> 409 | Implemented (2b) |

## Phase 3a usages
| Race | Primitive | Where |
|---|---|---|
| Two outlet managers / POS terminals set the same variant override | Optimistic lock (`version` column, `UPDATE ... WHERE version = :seen`) + `@retry_on_conflict(attempts=5)`; client-sent `version` = strict 409 `STALE_VERSION` (no retry) | `CatalogService.set_override`; 8 concurrent writers: 8 x 200, version 1 -> 9, one audit row each (20/20 runs) |
| First override for a pair inserted twice | Unique `(outlet_id, variant_id)`; the IntegrityError is retried as an update | same |
| Category moves forming a cycle (A under B while B under A) | `pg_advisory_xact_lock(CATALOG_CATEGORY_TREE)` around read-check-write of the tree | `CatalogService.update_category`; test: concurrent opposite moves -> one 200, one 409 |
| Outlet edits / zones / timings | `SELECT ... FOR UPDATE` on the outlet row | `OutletService._lock` |
| Cache stampede on a cold catalog key | Redis `SET NX PX` single-flight (owner-checked release via Lua) | `CachedProductRepository._cached` |

## Phase 3c-1 usages (coupons, ADR 0013)
| Race | Primitive | Where / evidence |
|---|---|---|
| Many checkouts take the last uses of a limited coupon | `SELECT ... FOR UPDATE` on the coupon row; limit checked on the row's `reserved_count + redeemed_count` (O(1)); hold row + counter `UPDATE n = n + 1` in the same transaction | `CouponRedemptionService.reserve`. 50 distinct buyers vs limit 10 -> exactly 10; 50 attempts by one customer vs per-user limit 2 -> exactly 2; 20/20 repeated runs; counters == recount after every scenario |
| Mutation check | the same race without `FOR UPDATE` | `{'reserved': 50}` vs limit 10: both race tests FAIL (the lock is what makes them pass) |
| Hot coupon: lock waits pile up | `SET LOCAL lock_timeout = COUPON_LOCK_TIMEOUT_MS` (2 s); SQLSTATE 55P03 -> 503 `COUPON_BUSY` + `Retry-After`, nothing written; `SET LOCAL` dies with the transaction (pooled connection back to the role default; tested on a 1-connection pool) | `CouponRedemptionService.lock_coupon` |
| Same checkout retried concurrently | unique `(coupon_id, idempotency_key)`; key checked before AND after the lock | 20 concurrent replays -> 1 row |
| Abandoned checkout keeps a use forever | `expires_at = now() + TTL` (DB clock); lazy release under the lock by the next reserve / redeem; sweep script, one short transaction per coupon | tests move time through the DB (`expires_at` in the past), never by freezing the app clock |
| Payment completes after the hold expired | redeem re-acquires under the lock; limit full -> honoured with `over_limit = true` + metric + WARN | three tests: re-acquired / honoured / refused after compensation |
| Admin edits a coupon while checkouts run | counters change via SQL (no ORM version bump), definitions via the ORM optimistic `version`; stale admin `version` -> 409 | regression test: PATCH -> PATCH with the returned version -> stale version 409 |
| Counters drift (bug, manual SQL, restore) | `scripts/verify_coupon_counters.py` recount (exit 1), `--fix` under the same row lock | `test_counter_verifier_reports_drift_and_fixes_it_under_the_lock` |

## Phase 3c-2 usages
| Race | Primitive | Where / evidence |
|---|---|---|
| Two admins edit the same flag | Row lock + ORM optimistic `version` (UPDATE ... WHERE version = :seen); stale -> 409 | `FlagAdminService`; PATCH -> PATCH with the returned version -> stale 409 test; guard test that the version counter is really mapped |
| On-call kills during an edit | Kill takes the row lock; version OPTIONAL (one-directional, idempotent target); already killed -> 409, nothing written | `FlagAdminService.kill` |
| A flag change during a snapshot load | Version key read BEFORE the Postgres load: the snapshot is stamped older, so the next poll reloads | `FlagService.refresh` |
| Several reload triggers at once (pub/sub + poll + resync) | One `asyncio.Lock` per process serializes reloads; the snapshot is swapped atomically (immutable object) | `FlagService._reload_lock` |
| Several API instances boot after a migration | Redis lock around the permission fingerprint check; a later instance sees the new fingerprint (no double bump) | `rbac/fingerprint.py`; 5 concurrent heals -> exactly one bump (20/20 runs) |

## Phase 5a-1: customers, addresses, cart
**Lock order (every multi-lock transaction follows it):** customer row -> carts (ascending id) -> addresses.

| Transaction | Locks, in order | Why |
|---|---|---|
| Address create / update / set default / delete | customer row (`lock_customer`) | serializes the cap and the default per customer |
| Merge guest -> customer | customer row, then BOTH carts in ascending id order (`lock_in_id_order`; the customer cart is created lock-free first) | two merges of one guest cart (same or different customers) cannot interleave or deadlock |
| Account deletion | customer row -> carts (id order, then deleted) -> addresses (soft-deleted) | the same order as merge / address writes: no cycle |
| Cart add / PATCH / remove / coupon | the cart row only | one lock: cannot take part in a cycle |

| Race | Primitive | Where / evidence |
|---|---|---|
| 20 concurrent "set default" for one customer | customer-row lock; the change is TWO statements (unset old, set new) in one transaction, because `uq_customer_addresses_default` is checked row by row and a single "flip" UPDATE can fail mid-statement | `AddressService.set_default`; 20 calls -> 20 x 200, exactly one default. Mutation (no lock): 500 / 503 responses |
| 20 concurrent inserts at count 9 (cap 10) | count + insert under the customer-row lock | service-level test (20 transactions; the count is slowed 50 ms to widen the window): exactly 1 created, 19 `ADDRESS_LIMIT_REACHED`. Mutation (no lock): 20 created |
| Deleting the default | soft delete + promote the newest remaining (`UPDATE ... WHERE id = (SELECT ... ORDER BY created_at DESC LIMIT 1)`) in the same transaction | `test_deleting_the_default_promotes_the_newest_remaining` |
| 50 concurrent adds of one variant | ONE statement `INSERT ... ON CONFLICT (cart_id, variant_id) DO UPDATE SET qty = LEAST(cart_items.qty + EXCLUDED.qty, cap)` under the cart row lock; the cart itself is created race-free with `INSERT ... ON CONFLICT DO NOTHING` on the partial unique index | 50 x qty 1 -> qty 50 and ONE cart; 50 x qty 3, cap 20 -> 20. Mutation (read-modify-write, no lock): both tests fail |
| Distinct-lines cap | line count checked under the cart row lock | `test_line_cap` |
| Concurrent PATCH of a quantity | optimistic `version` checked under the cart row lock (the ORM bumps it on every cart change) | 10 PATCHes with the same version -> 1 x 200, 9 x `STALE_VERSION` |
| Two merges of the same guest cart | customer lock + id-ordered cart locks; the guest cart's status is re-checked AFTER the lock | same customer: merged once (qty 4, not 8), both calls return the same report; two customers: one wins, the other 404 |
| Coupon apply vs a concurrent item change | evaluate + attach in ONE transaction holding the cart row FOR UPDATE; the add waits (or apply waits for the add) | 10 races per run, both orders exercised (6 applied after the add / 4 MIN_ORDER before it, 20/20 runs): version always = before + 1 (add) + 1 (only if attached), never a coupon attached on a stale evaluation |
| Merge loser after a rollback | re-read the guest cart after `rollback()` (the rollback expired every loaded object; lazy-loading in async = MissingGreenlet = 500) | found by the two-customer race test; fixed |

All concurrency tests run at the SERVICE level (each call its own transaction and pooled connection): the in-process
HTTP client staggers the requests of one token, which hid the address-cap race entirely. 20/20 runs, 8 tests each.

## Phase 5b-1: checkout saga (ADR 0011 / 0021)
**Lock order inside a saga step:** saga row (`FOR UPDATE`, the runner) -> cart row -> coupon row (`FOR UPDATE`) ->
inserts that reference the coupon. Never the other way round.

| Where | Primitive | Why |
|---|---|---|
| One checkout per customer | `RedisLock` (SET NX PX, token, Lua release, auto-extend), **fail-open** | Turns concurrent submits into an early 409; correctness never depends on it (tested with Redis down) |
| Saga step | `SELECT ... FOR UPDATE` on `checkout_sagas` + `SET LOCAL lock_timeout` | Two runners (request, retry, recovery job) never run the same step; the state is re-read under the lock |
| Placement | cart row `FOR UPDATE` + `status = ACTIVE` + `version = priced version` | A cart edited / emptied / checked out meanwhile -> CART_CHANGED (compensate) |
| Placement | UNIQUE `orders.cart_id`, UNIQUE `orders.checkout_saga_id` | The database's last word on "one order" |
| Idempotency | UNIQUE (customer, scope, key), `INSERT ... ON CONFLICT DO NOTHING` in the saga's transaction | Same-key races resolve to one saga; the loser answers from the winner |
| Coupon hold / redeem | coupon row `FOR UPDATE` (ADR 0013), hold key `checkout:<saga>` | Exact limits; a retried step gets the same hold |
| Transient waits | step retried in place (3x, jittered), reason logged | Hot coupon row in a flash sale; deadlocks must stay ZERO (asserted) |
| One live checkout per customer (5b-2) | partial UNIQUE `checkout_sagas(customer_id) WHERE state NOT IN (COMPLETED, FAILED)` | An ONLINE saga waits minutes for its payment; a second checkout meanwhile could charge twice -> 409 CHECKOUT_IN_PROGRESS |
| Payment outcome (5b-2) | saga row `FOR UPDATE` -> intent row `FOR UPDATE`, in the consumer's dedupe transaction | Event vs reconciliation vs a second delivery: one wins, the others see the new state (capture wins) |

**Bug found (story 19):** placement inserted the order (its FK to `coupons` takes `FOR KEY SHARE` on the coupon row)
BEFORE redeeming (`FOR UPDATE` on the same row). Two placements each held KEY SHARE and waited for the other's:
a deadlock. Fix: redeem first; the FK check then rides on our own lock. The 50-buyer race test asserts zero
deadlock retries (mutation: 44 deadlocks with the old order).

## Phase 5c: order modify / cancel (ADR 0024 / 0025)
**Lock order (one transaction, no saga):** order row (`FOR UPDATE` + the DB clock in the same statement) -> stock
rows (`StockPort.replace`, Phase 8: in variant-id order) -> coupon row **LAST** (`adjust` / `release`). Checkout takes
the coupon row BEFORE inserting a NEW order row, which no other transaction can hold yet: the two orders cannot form
a cycle. An admin coupon edit locks only the coupon row (tested: deactivation during 5 concurrent modifies on one hot
coupon, no deadlock, no counter drift).

| Where | Primitive | Why |
|---|---|---|
| Modify / cancel / any status change | `SELECT order, now() ... FOR UPDATE` + `SET LOCAL lock_timeout` (`ORDER_LOCK_TIMEOUT_MS`, 503 ORDER_BUSY) | Serializes every change of ONE order; the window is checked against the DB clock read under that lock |
| Modify | ORM `UPDATE ... WHERE id AND version = seen` (`version_id_col`) + `expected_order_version` from the client | Compare-and-set: a stale client gets 409 STALE_VERSION; a writer that forgot the lock cannot lose an update |
| Status change | `OrderStateMachine.transition`: `UPDATE ... WHERE status = <from> AND version = <seen>` + status-log row | The ONE status path (architecture test). Modify vs outlet confirm: whichever is second sees the first's result |
| Same key, 20 at once | key re-checked UNDER the order lock; key row born COMPLETED in the same transaction; `ON CONFLICT DO NOTHING` | The first commits change + answer together; every waiter replays it (tested: 1 revision, 1 event, 20 identical bodies) |
| Coupon of a modified order | coupon row `FOR UPDATE` last; `adjust` changes amounts only (counters untouched); `release` decrements | Same one use; no double count; `verify_coupon_counters` clean |

**Mutation check (G7):** without the order row lock AND the compare-and-set (lock removed, CAS predicates removed,
`version_id_col` off), the modify-vs-confirm race lets a modify land on a CONFIRMED order and the same-key race
applies twice (PROGRESS has the numbers).

## Phase 6a: refunds (ADR 0027)
**Lock order:** order row -> intent row -> refund row (planner and settle step alike); a late capture: intent row ->
refund rows. The provider call never runs inside a transaction.

| Where | Primitive | Why |
|---|---|---|
| Plan | order `FOR UPDATE`; refund INSERT ... ON CONFLICT (idempotency_key) DO NOTHING | One refund per (order, version); the amount moves to `refunds_issued` in the same transaction |
| Issue | claim `FOR UPDATE SKIP LOCKED` -> PROCESSING + claimed_at, committed | Two issuers never take the same row (tested: 5 concurrent, 1 provider refund each) |
| Exactly once at the provider | refund key = provider idempotency key | A crash after the provider's answer re-finds the SAME refund (tested); the mutation removing both this and the claim refunds twice |
| Webhook | event id INSERT ... ON CONFLICT DO NOTHING in the effect's transaction | Concurrent duplicate deliveries: one applies, the others answer "duplicate" |
| Refund vs modify | both under the order row lock | A planned refund bumps the version: a stale modify gets 409 (tested racing) |

## Phase 6b: the wallet (ADR 0028)
**The wallet row is always the LAST lock:** saga -> cart -> coupon -> wallet (checkout); order -> intent -> refund ->
wallet (refunds); adjustment -> wallet (approval); intent -> top-up -> wallet (top-ups). System accounts are never
locked (their balance is derived), so wallets of different customers never contend.

| Where | Primitive | Why |
|---|---|---|
| Every movement | customer wallet row `FOR UPDATE` + `SET LOCAL lock_timeout` (503 WALLET_BUSY) | Serializes one wallet; the overdraft check reads the locked balance |
| Same event twice | UNIQUE `ledger_entries.idempotency_key`, checked before and UNDER the lock | 20 concurrent posts of one key -> one entry (tested, mutation-checked) |
| Never negative | CHECK `balance_paise >= 0` (+ the code's check) | 50 concurrent debits on room for 10 -> exactly 10 (tested; with the code check removed the DB still refuses: killed by the error type) |
| Never unbalanced / rewritten | deferred constraint trigger (sum = 0 at COMMIT) + append-only trigger | No code path can post half an entry or edit history (attacked with SQL in tests) |

## Phase 7a: outlet order flow + kitchen (ADR 0029)
**Lock order:** order row -> kot rows (by id) -> (stock, Phase 8) -> coupon row. KOT creation: order row -> advisory
`KOT_NUMBER` (outlet, business day). The chef claim locks ONLY a kot row (SKIP LOCKED) and never waits for an order;
commands: command_log row -> kot row. No path takes a kot row and then an order row, so no cycle.

| Where | Primitive | Why |
|---|---|---|
| accept / reject / hand moves / staff cancel | order row `FOR UPDATE` + DB clock, CAS on (status, version) | Accept vs the customer's cancel / modify: one outcome; a modify never lands after an accept (4 rounds x 20 runs) |
| Auto-reject job | lock-free scan (`ix_orders_pending_since`) -> per order: row lock + re-check with the DB clock | An accept that won the race is left alone (tested both ways) |
| Chef claim | `FOR UPDATE SKIP LOCKED LIMIT 1` on the open queue | 24 concurrent claims for 12 tickets -> 12 claimed, each once; a held ticket is skipped, not waited for (plain FOR UPDATE: still correct, but serial: killed by the held-ticket test) |
| KOT numbers | `pg_advisory_xact_lock(KOT_NUMBER, hash(outlet, day))` -> `max + 1` -> INSERT; UNIQUE backstop | Gap-free with racing creators and rollbacks (24 creators, every 5th rolls back -> 1..19, retries 20..24) |
| KOT creation twice | processed_events marker + `uq_kots_order_station` + "missing stations only" under the order lock | A duplicate / marker-less redelivery creates nothing |
| Start / done / void | order row, then kot row; CAS on (status, version) | The order follows its tickets atomically; cancel vs done ends VOID+CANCELLED or DONE+READY, never a deadlock |
| Undo | command_log row `FOR UPDATE` + `uq_command_log_undoes` | Two undos of one command: one wins, the other 409 |
| Auto-assign | none (a read-only least-load query) | A hint: two tickets at once may pick the same chef; the invariant is the claim + the ticket row |

## Phase 7b: live streams + station capacity (ADR 0030)
**Lock order (start):** order row -> kot row -> station row (`FOR UPDATE`, only when a kitchen_stations row exists).
Nothing takes a station row and then a ticket or an order (station updates lock only the station), so no cycle.

| Where | Primitive | Why |
|---|---|---|
| The last capacity slot | station row `FOR UPDATE`, then count IN_PROGRESS (Read Committed: fresh snapshot after the lock) | Two chefs starting the last slot: one starts, one 409 STATION_AT_CAPACITY (tested with real concurrency, 20/20) |
| Live frames | none: per-socket version high-water + snapshots | Duplicates / reordering / losses never move a screen backwards; no lock on the hot path |
| Live socket caps | in-process counters (per subject, per process) | Bounded memory; 1013 asks the client to retry |

## Phase 7c-1: POS (ADR 0031)
**Lock order:** bill row -> (send: a NEW order row) ; a sent bill's void: bill row -> order row -> its kot rows ->
stock -> coupon. Nothing takes an order and then a bill (7a's staff cancel refuses POS orders).

| Where | Primitive | Why |
|---|---|---|
| Every bill command / undo / send | bill row `FOR UPDATE` + ORM version CAS; the version bumps on EVERY command | Two terminals: 20 concurrent adds all counted (merged lines); a stale screen gets 409 even after a line-only change |
| One open shift per cashier per outlet | partial UNIQUE `uq_pos_shifts_open` (+ a savepoint so the refusal is a clean 409) | A double "open shift": one shift (tested concurrently) |
| Send twice | bill lock (the second sees SENT and answers it) + `uq_orders_pos_bill` | One order, one OrderConfirmed |
| Two undos at once | bill lock + the stack top re-read under it + `uq_command_log_undoes` | Two DIFFERENT commands undone, never one twice |

## Phase 7c-2: counter payment, invoices, shift close (ADR 0032)
**Lock orders:** payment: bill -> shift (FOR SHARE) -> order -> (payments, under the bill lock) -> the customer's
wallet row -> INVOICE_NUMBER advisory (last). Online invoice: order -> INVOICE_NUMBER. Close: shift FOR UPDATE only.
Void (7c-1): bill -> order -> kots -> stock -> coupon. No path takes an order then a bill, or the advisory lock before
a row lock.

| Where | Primitive | Why |
|---|---|---|
| Never overpay a bill | bill row `FOR UPDATE`; due = total - captured - pending read under it | Four tills racing for the last rupee: one captures, the rest 422 (tested) |
| A double tap | bill lock + replay probe before AND after it + `uq_pos_payments_bill_key` | One payment, both answers identical (tested concurrently) |
| One QR out per bill | partial UNIQUE `uq_pos_payments_pending` | A second UPI while one is pending: 409 |
| No void after payment | VoidBill counts CAPTURED / PENDING payments under the SAME bill lock | No payment can slip in between the check and the void |
| Gap-free invoice numbers per outlet per FY | `pg_advisory_xact_lock(INVOICE_NUMBER, hash(outlet, FY))` -> max(seq)+1 -> INSERT; `uq_invoices_outlet_fy_seq` backstop | Eight tills settling at once: seq 1..8, no gap, no duplicate (tested) |
| One invoice per order | the order row lock before the "exists?" probe + `uq_invoices_order` | The counter and the consumer (or two deliveries) serialise; the second finds the first |
| Close vs a payment / cash movement / new bill | close: shift `FOR UPDATE`; writers: shift `FOR SHARE` (READ COMMITTED re-checks status after the wait) | The Z-report matches the drawer rows in both orders (tested); a late writer gets 409 POS_SHIFT_REQUIRED |
| Wallet then numbering | `RESET lock_timeout` after the ledger post | The wallet's short lock timeout must not bound the numbering lock wait |

## Phase 8a: inventory (ADR 0033)
**Lock orders:** reserve: stock rows (FOR UPDATE, item-id order, ONE statement) -> (a NEW hold). Release / replace /
consume: the hold (FOR UPDATE) -> its stock rows (item-id order). Adjust: the stock row. Checkout: saga -> stock rows;
cancel: order -> hold -> stock rows; counter send: bill -> stock rows; void: bill -> order -> kots -> hold -> stock rows.
No path takes stock rows and then a hold that already exists, so no cycle.

| Where | Primitive | Why |
|---|---|---|
| 100 buyers, stock 10 (SPEC) | stock row `FOR UPDATE`; available = on_hand - reserved read under it; CHECK `on_hand >= reserved` | Exactly 10 orders, 90 OUT_OF_STOCK (tested) |
| Orders sharing ingredients | rows locked in ITEM-ID order whatever the recipe order | Opposite-order lines, 30 at once: no deadlock (`pg_stat_database.deadlocks` = 0) |
| A retried reserve (same key) | hold probe before AND after the locks + `uq_stock_holds_key` | One hold per saga / bill |
| Cooking vs a cancel | both lock the hold first; a cancel after PREPARING consumes, the consumer then finds it spent | Never released after cooking, never consumed twice |
| Consumption vs an adjustment | the same stock row lock; batches written only under it (their ORM version: a backstop) | Nothing lost; the books agree (tested) |
| The reorder level | OPTIMISTIC: ORM version CAS + `@retry_on_conflict` (3 tries, jitter); stale `expected_version` -> 409 | Six managers at once while holds bump the version: 200 or 409 STALE_VERSION, never a 500 |

## Phase 8b-1: purchasing (ADR 0034)
**Lock orders:** every purchase-order change locks the order row FOR UPDATE first. A goods receipt then locks the stock
rows in item-id order (`Movements.lock`, the same statement holds and adjustments use). Nothing takes a stock row and
then an order row, so goods in cannot deadlock with checkouts (hold -> stock rows) or adjustments (stock rows).

| Where | Primitive | Why |
|---|---|---|
| Two deliveries against one order | order row `FOR UPDATE`; outstanding read under it; CHECK `packs_received <= packs_ordered` | Never over-received: 6 racing deliveries of 3 packs on 5 -> one 201, five 409 GRN_OVER_RECEIPT (tested) |
| A retried GRN submit | receipt by (order, Idempotency-Key) before the lock AND under it; `uq_goods_receipts_po_key` | The same key six times at once: ONE receipt, five replays, one audit row |
| Goods in vs checkouts on the same item | order -> stock rows (item-id order); checkouts hold -> stock rows | A delivery racing 30 checkouts: no deadlock (`pg_stat_database.deadlocks` unchanged), the books agree |
| Approve vs cancel | both lock the order and check the version the caller saw | Exactly one wins; the other 409 STALE_VERSION / INVALID_STATE_TRANSITION, never a 500 |
| One preferred supplier per item | partial UNIQUE index; the switch un-prefers the old one in a savepoint | Two at once: one wins, the other 409 |

## Phase 8b-2: wastage, transfers (ADR 0035)
**Lock orders:** wastage: the stock row. Dispatch: the source's stock rows (item-id order), then a NEW transfer row.
Receive / cancel: the transfer row FOR UPDATE, then ONE outlet's stock rows (item-id order). No step locks two
outlets' rows, and nothing takes a stock row and then an existing transfer: no cycle with holds or goods in.

| Where | Primitive | Why |
|---|---|---|
| Wastage / dispatch vs checkouts | the stock row lock; free = on_hand - reserved read under it | 6 x 100 g wasted (or sent) racing 15 checkouts on 10 portions: nothing held is taken, the books agree, no deadlock (tested) |
| Receive vs cancel | the transfer row `FOR UPDATE` + `TRANSFER_TRANSITIONS` | Exactly one wins, five times out of five; the loser 409 |
| A retried dispatch | key probe before the locks AND under them (before the stock check); `uq_stock_transfers_from_key` + savepoint | Six at once: ONE transfer, five replays, one audit row |
| Two receipts into a new stock row | `INSERT ... ON CONFLICT DO NOTHING` then `FOR UPDATE` | Both counted; value conserved |

## Phase 8c-1: stock counts (ADR 0036)
**Lock orders:** counting a line: the count row FOR SHARE (counters in parallel). Submit / cancel: the count row FOR
UPDATE. Post: the count row FOR UPDATE, then the outlet's stock rows (item-id order). Nothing locks a stock row and
then a count: no cycle with holds, goods in, wastage or transfers.

| Where | Primitive | Why |
|---|---|---|
| Post vs checkouts | the stock row lock; free = on_hand - reserved read under it | a count losing 400 g of 1000 racing 15 checkouts on 10 portions: either it posts and at most 6 hold, or it is refused 409 and nothing moves; no deadlock (tested) |
| The same count posted 4x at once | the count row `FOR UPDATE` + `COUNT_TRANSITIONS` | applied once (one COUNT_OUT row, one audit row); the others 409 |
| Six counts opened at once | partial UNIQUE (outlet) WHERE live + savepoint | one opens, five 409 COUNT_ALREADY_OPEN |
| Recounts racing the submit | FOR SHARE vs FOR UPDATE; `clock_timestamp()` | a recount lands before the submit or is refused; no line has counted_at > submitted_at (tested 5 rounds x 8 recounts) |

## Phase 8c-2: expired stock, the expiry watch, the digest (ADR 0037)
**Lock orders:** unchanged for every quantity change (stock rows FOR UPDATE, item-id order); the expired quantity is
READ in the same locking statement (a correlated subquery: no lock on batches, no extra round trip). The expiry watch
takes NO stock row lock: only batch rows, `FOR UPDATE OF b SKIP LOCKED` (never waits for a deduction). The digest
locks nothing; its dedupe is a UNIQUE insert.

| Where | Primitive | Why |
|---|---|---|
| Hold vs expiry | the stock row lock; usable free = on_hand - expired - reserved read under it | "today" is the transaction's `now()`, so one hold sees one date; only-expired stock is OUT_OF_STOCK |
| Expiry watch vs a deduction writing a batch | `FOR UPDATE ... SKIP LOCKED` | the job skips the row (alerted next run) and never stalls checkout; the stage is not in the ORM version, so the deduction's CAS never fails |
| 20 watches at once (zombie leader) | the row lock + `WHERE stage < target`, re-checked after a concurrent COMMIT (EvalPlanQual) | each (batch, stage) alerted exactly once (tested) |
| Stage and alert | ONE transaction: `UPDATE ... RETURNING` -> outbox rows | a crash loses or duplicates neither |
| 10 digests at once | `inventory_digest_runs` UNIQUE (outlet, local_date, kind) ON CONFLICT DO NOTHING, with the outbox row | the second waits on the index, inserts nothing, writes nothing (tested) |

## Phase 8c-3b: menu overlay cache (ADR 0039)
* **Bumps after COMMIT only** (session-carried UoW hooks): a rollback bumps nothing; a crash between COMMIT and INCR is
  bounded by the 30 s TTL.
* **Read-version-first:** read the four versions, compute, store under THOSE versions: a concurrent bump makes the
  entry unreachable. Single flight on a miss (`SingleFlight`, shared with the catalog cache).
* **Crossings under the locks:** the hold's crossing check is the same statement as its availability check, after the
  stock row locks (item-id order); other movers read free stock right after the locks and compare after their writes,
  still under them.
* **Recipe / combo edits vs stock moves:** `lock_menu_inputs` takes every outlet's stock rows of the ingredients in
  (item, outlet) order (consistent with the movers' item order within an outlet: no deadlock cycle).
* Tests: `test_overlay_cache.py` (compute/store race by hook, recipe-vs-stock race by pg_stat_activity wait, rollback),
  `test_overlay_property.py` (writer sequences, 50 readers during sales).

## Phase 9a: dispatch (ADR 0040)
* **LOCK ORDER:** order -> delivery -> offer -> rider (two riders: id order). Cancels and finishes lock the order first;
  the dispatch loop and the dispatcher's commands never lock the order.
* **SKIP LOCKED queue:** the dispatch loop takes the oldest UNASSIGNED delivery FOR UPDATE SKIP LOCKED, one per short
  transaction; replicas share the queue; expiry finds candidates without a lock and locks the delivery SKIP LOCKED.
* **Capacity:** `riders.active_count` only under the rider row lock (CHECK 0..max_active as the backstop).
* **Uniqueness:** one active delivery per order; one pending offer per delivery and per rider (partial UNIQUEs; the
  offer insert in a SAVEPOINT).
* Tests: `test_delivery_concurrency.py` (capacity 3 -> 2, parallel loops, accept vs assign, accept vs expiry, cancel vs
  accept), each ending with the invariant active_count = deliveries held.

## Phase 10a-1: the notification pipeline (ADR 0048)
* **One send per command, no lock across the provider call.** Claim = one short transaction: `SELECT ... FOR UPDATE`
  on the delivery row, then SENDING, attempts + 1, `claimed_until` = DB now + `NOTIFICATION_SEND_LEASE_S`. Two
  consumers holding the same command (a rebalance, a redelivery, a replay) serialize on the row lock: the second
  sees SENDING with a running lease ("busy", RetryableError -> the retry tier) or a settled row ("duplicate").
* **Attempt guard.** Every write after the claim is `UPDATE ... WHERE id = :id AND state = 'SENDING' AND attempts =
  :n`: a consumer whose lease ran out (a long GC pause, a stuck call) and whose row was claimed again cannot overwrite
  the newer attempt's outcome (it gets no row and reports "duplicate").
* **The lease covers a call.** Settings refuse `NOTIFICATION_SEND_LEASE_S < 2 x NOTIFICATION_SEND_TIMEOUT_S + 5`: one
  timeout waiting for a bulkhead slot (bounded) + one timeout for the call.
* **No answer is not "not sent".** The lease is ENDED (not the state): the next try claims it at once and sends the
  SAME key. Only "never called" (breaker open, bulkhead full) goes back to QUEUED.
* **Bulkhead.** Per channel per process an `asyncio.Semaphore(NOTIFICATION_MAX_IN_FLIGHT)` (acquire bounded by one
  send timeout) + a breaker; per channel a consumer group. The simulated provider sleeps its latency with no
  connection held, so a slow channel never starves another of the (shared) mock pool.
* **The dedupe key** (`uq_notification_deliveries_dedupe`, partial unique): two requests for the same fact race on
  the index; `ON CONFLICT DO NOTHING` makes the loser write neither a row nor a command.
* Tests: `tests/integration/test_notifications.py` (two consumers at once -> one provider message; a dead
  consumer's running lease -> busy, then taken over; a lost answer -> same key, one message).

## Phase 9c-3: delivery photos (ADR 0047)
* **One photo per delivery without a lock across S3:** the upload is created first (media's init commits; no
  delivery lock held while S3 is called), then ONE conditional UPDATE claims the delivery (the rider's, inside the
  window on the DB clock, no live photo). Two concurrent claims serialise on the delivery's row lock and the second
  re-evaluates the WHERE against the first's committed `photo_upload_id`: exactly one wins; the losers' uploads are
  ABORTED (compensation). Backed by `uq_deliveries_photo_upload`.
* **The claim takes only the delivery row**, never the order: it fits the global order (order -> delivery -> ...) and
  a start racing the handover (which locks order -> delivery) just takes turns on the delivery row.
* **The purge** locks the due upload rows FOR UPDATE SKIP LOCKED: two runs never take the same photo.
* Tests (`test_delivery_photo_concurrency.py`: **20 / 20 runs in a row**, 2026-12-01): three starts for one delivery
  at once (one 201, two 409, the losers ABORTED or never created); a start racing the handover (both succeed, the
  delivery DELIVERED with the photo); two purge runs at once (each photo purged exactly once).
* Mutation checks: the claim without its "no live photo" condition -> the three-starts test fails; the purge without
  its row locks -> the two-runs test fails (6 purges counted for 3 photos).

## Phase 9c-1: rider COD cash (ADR 0043)
* **LOCK ORDER, two families that never cross:**
  * deliver / confirm (the collection): order -> delivery -> offer -> rider. The collection rides the rider lock the
    finish already takes; the order's capture rides its status UPDATE.
  * deposit / reversal: rider -> the POS shift (FOR SHARE). They never lock an order or a delivery, and no path locks
    a shift before a rider, so the two families cannot deadlock.
  * a COD hand move without a rider: order -> the POS shift FOR SHARE. A shift close takes the shift FOR UPDATE and
    no order: it waits for the hand move or the hand move finds the shift closed (409).
* **The stored balances** (`cash_in_hand_paise`, `shortfall_open_paise`, `cash_held_since`) change only under the rider
  row lock, in the transaction that writes their ledger rows; CHECKs >= 0 are the backstop.
* **The stale screen:** `expected_balance_paise` is compared under the lock: a delivery that finished while the rider
  stood at the counter makes the deposit 409 RIDER_CASH_BALANCE_CHANGED, never a wrong count.
* **Same-key taps:** the Idempotency-Key is looked up AFTER the rider lock, so repeats serialise behind the first and
  replay its answer (the key row is written in the deposit's transaction; a unique index is the backstop).
* **The cash limit:** the candidate search only pre-filters (no lock). Accept, assign, reassign and undo check the
  exposure under the rider row lock, where in-flight COD grows; two assigns at once serialise there. Offers add no
  exposure (at most one pending offer per rider, partial UNIQUE).
* **The aging job:** `FOR UPDATE SKIP LOCKED` on riders (a rider being changed right now is skipped till the next run);
  its flag is outside the ORM version, so a concurrent deposit's compare-and-set never fails because of it.
* Tests (`test_rider_cash_concurrency.py`, each run 20 times in a row): two deposits + a delivery for one rider; twenty
  taps with one key; three concurrent assigns near the limit; SIGKILL before / after COMMIT. Each ends with the
  invariant: balances = ledger sums, nothing negative, every deposit has its drawer movement, no HELD collection at 0.
* **Mutation check:** without the rider row lock in the deposit, the two concurrency tests fail (see PROGRESS 9c-1).

## Phase 9c-2b-2: rider payouts at the bank (ADR 0046; verified 2026-11-30)
* **GLOBAL LOCK ORDER (extends 9c-2b-1):** outlet rate-card advisory lock -> order -> delivery -> offer ->
  adjustment -> payout batch -> **payout line** -> rider (id order, all at once) -> variance row -> POS shift;
  **payout account** after the rider.

  | Path | Locks |
  |---|---|
  | claim (consumer / job) | payout lines only: `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)`, committed before the bank is called (two senders never take the same line) |
  | the bank call | NONE: no transaction is open while the bank answers |
  | settle (one answer) | the batch row -> the line -> (FAILED) the rider -> the rider's payout account (only if it still has the reference the line was sent to) |
  | release (the call never made) | the line (a conditional UPDATE on status + attempts) |
  | account set (now with the bank) | the bank call BEFORE any write; then one upsert of the account row |

  Settles of one batch take turns on the batch row, so the answer that leaves no line APPROVED / SENDING completes
  the batch exactly once. No path locks a rider and then a line or a batch: no cycle with 9c-2a / 9c-2b-1.
* **Never paid twice, by construction:** the bank's transfer key is the line's id on every attempt; APPROVED means
  "the bank never received it" (a line goes back to APPROVED only when the call was never made); once a call was
  made only the bank's answer moves the line, and the job ASKS (`transfer_status`) before it sends the same key
  again. A redelivered RiderPayoutApproved, a second consumer replica and the job racing the consumer all find
  nothing APPROVED to claim.
* Tests (`test_rider_payout_bank_concurrency.py`: **20 / 20 runs in a row**, 2026-11-30):
  * the consumer, a redelivery and the job sending one batch at once;
  * two answers for the last two lines of a batch at the same moment (one completion);
  * a refused line given back while the earnings consumer credits and a DEDUCT takes from the same rider;
  * a refused line racing a manager entering the rider's account again (the new account is never flagged);
  * two job runs at once on a stuck line whose answer was lost.

## Phase 9c-2b-1: rider payouts (ADR 0045; verified 2026-11-30)
* **GLOBAL LOCK ORDER (extends 9c-2a):** outlet rate-card advisory lock -> order -> delivery -> offer -> adjustment
  -> **payout batch** -> rider (id order, all at once) -> variance row -> POS shift.

  | Path | Locks |
  |---|---|
  | draft | the outlet's draft slot (the batch INSERT waits on the partial unique index `uq_rider_payout_batches_outlet_draft`) -> the payable riders (FOR UPDATE, id order, one statement) |
  | approve | the batch row (FOR UPDATE) |
  | cancel | the batch row -> its riders (FOR UPDATE, id order) |
  | expiry job | the batch row FOR UPDATE SKIP LOCKED -> its riders |
  | payout account set | none: one upsert; the draft snapshots whatever it reads under its rider lock |

  No path locks a rider and then a batch: no cycle with 9c-2a's paths (they all end at the rider).
* **The period boundary is a number, not a time:** every ledger row's `pay_period` is stamped by a BEFORE INSERT
  trigger from the rider row, and every writer holds the rider lock. A draft writes its PAYOUT rows first (stamped
  with the closing period), then moves the riders to the next period. An earning that waited for the rider lock
  behind a draft lands in the NEW period even though its transaction started earlier (a `created_at` boundary would
  misplace it).
* Tests (`test_rider_payouts_concurrency.py`: **20 / 20 runs in a row**, 2026-11-30):
  * two drafts of one outlet at once;
  * a draft racing the earnings consumer and a DEDUCT of the same rider;
  * two approvers at once, then an approve racing a cancel;
  * the expiry job racing an approval;
  * a draft racing an EARNINGS adjustment approval.

## Phase 9c-2a: rider pay (ADR 0044; verified 2026-11-30)
* **GLOBAL LOCK ORDER:** outlet rate-card advisory lock -> order -> delivery -> offer -> adjustment -> rider (id
  order, all at once) -> variance row -> POS shift. Each path takes a subset, in this order:

  | Path | Locks |
  |---|---|
  | deliver / confirm / fail (9a, 9c-1) | order -> delivery -> offer -> rider |
  | deposit / reversal (9c-1) | rider -> POS shift FOR SHARE |
  | **resolve a variance** | rider (FOR UPDATE) -> the variance row (FOR NO KEY UPDATE, taken by the INSERT trigger `rider_cash_resolution_check`). It never locks a POS shift (a resolution moves no drawer cash) |
  | adjustment approve / reject | the adjustment row (FOR UPDATE) -> rider |
  | the rider-earnings consumer | the outlet's rate cards (advisory, SHARED) -> rider |
  | rate-card publish, the pending sweep | the outlet's rate cards (advisory, EXCLUSIVE) -> the riders of the priced deliveries (all at once, id order) |
  | adjustment expiry job | adjustment rows FOR UPDATE SKIP LOCKED (nothing else) |

  No path locks a rider and then an adjustment, a variance and then a rider, or a shift and then a rider: no cycle.
  The resolve path already took the rider first (same as deposit), so no code change was needed.
* **Why the variance row is locked by a trigger:** two decisions on one variance must not both pass "never past the
  shortfall". The application's rider lock already serialises them; the trigger's row lock makes the DATABASE enforce
  it for any writer (tested on two app-role connections: the second waits, then sees what is left).
* **Why the rate-card advisory lock:** "the card in force at t" must not change between reading it and committing the
  earning priced from it. A publish takes the lock EXCLUSIVE and reads the clock (`clock_timestamp()`) AFTER the wait,
  so a new card always starts after every delivery already priced. Pricing takes it SHARED (consumers do not block
  each other). A back-dated card is allowed only before the outlet's earliest card, so it can only cover deliveries
  that are waiting, never one already paid.
* **Stored balances** (`earnings_balance_paise`, `earned_period_paise`, `deducted_period_paise`) change only under the
  rider row lock, in the transaction that writes their ledger rows; CHECKs (>= 0, deducted <= earned) are the backstop.
* **The stale screen:** a DEDUCT / WAIVE names `expected_open_paise`, compared under the lock (409
  RIDER_VARIANCE_CHANGED); an adjustment decision names `version` (409 STALE_VERSION).
* **Same-key taps:** a decision's Idempotency-Key is looked up after the adjustment row lock (taps take turns and
  replay); a request's key has no lock to wait on: a same-key twin that loses the insert gets 409
  IDEMPOTENCY_IN_PROGRESS and its retry replays.
* Tests (`test_rider_pay_concurrency.py`, each to be run 20 times in a row): one delivery event consumed three ways at
  once; three reviewers on one variance; a DEDUCT racing the consumer and a deposit; **a deposit and a resolve of one
  rider at once (no deadlock: a 30 s timeout would catch a hang)**; a card publish racing the consumer; two approvers.
  Each ends with the pay invariant: balances / periods = ledger sums, nothing negative, one EARNING per delivery, no
  pending row for a paid delivery, plus the 9c-1 cash invariant. **Results: 20 / 20 runs in a row** (after a test
  fix: the deposit-vs-resolve test never consumed its second delivery).
* **Mutation checks:** the trigger's FOR NO KEY UPDATE removed and UNIQUE (delivery_id, kind) removed: caught. CHECK
  earnings_balance >= 0 removed: **survived** at first (the app checks first, no test reached the CHECK); the guard
  test `test_a_riders_pay_figures_never_go_below_zero` was added and now catches it.

## RedisLock caveats
* Single Redis node, no Redlock. If Redis fails over, a lock can be lost.
* No fencing token: a process paused longer than the TTL can still act. **Every** Redis-locked operation must
  also be safe at the DB level (row lock / unique constraint / idempotency key). The lock reduces contention;
  the database guarantees correctness.
* `auto_extend=True` renews at ttl/3. If renewal fails, `lock.lost` becomes True and a warning is logged.

## Tests
- 5b-1: `tests/integration/test_checkout_saga.py` (crash before / after every step's commit x retry / recovery,
  compensation with crashes, deadlines, 50 buyers vs a 10-use coupon, double submit with Redis up and down, same key
  8x at once).
* 1b: Redis lock exclusivity, safe release after expiry, blocking acquire, auto-extend (fakeredis + Lua);
  advisory lock serialization across two real Postgres transactions (`tests/infra`).
* 3c-1: coupon races above (separate pooled connection per buyer, pool >= concurrency).
* 5a-1: `tests/integration/test_cart_concurrency.py`, `test_addresses.py` (concurrency tests), 20/20 runs.
* 5c: `tests/integration/test_order_concurrency.py` (modify vs modify, modify vs cancel, modify vs outlet confirm in
  both orders, modify vs coupon deactivation on a hot coupon, 20 same-key modifies, 20 same-key cancels), 20/20 runs;
  `test_order_crash.py` (SIGKILL before / after COMMIT).
* 7a: `tests/integration/test_kitchen_concurrency.py` (SKIP LOCKED claims, gap-free numbering with rollbacks, accept vs
  cancel / modify, staff cancel vs chef done, auto-reject vs accept), 20/20 runs.
* 7b: `test_kitchen_concurrency.py::test_two_chefs_racing_for_the_last_capacity_slot_one_wins`, 20/20 runs.
* 7c-1: `tests/integration/test_pos_concurrency.py` (two terminals, double open shift, double send, concurrent undos), 20/20 runs.
* 7c-2: `tests/integration/test_pos_payments_concurrency.py` (eight tills -> seq 1..8, double tap, race for the last rupee, a payment waits for the bill lock (FOR NO KEY UPDATE: not the FK check, story 49), close vs drawer write in both orders), 20/20 runs.
* 8a: `tests/integration/test_inventory_concurrency.py` (100 buyers / 10 portions -> exactly 10, opposite line orders without deadlock, the same key twice at once, consumption vs adjustment, the optimistic reorder level), 20/20 runs.
* 8b-2: `tests/integration/test_stock_moves_concurrency.py` (wastage / dispatch racing checkouts, receive vs cancel, the same dispatch key six times, two receipts into one new stock row), 20/20 runs.
* 8c-1: `tests/integration/test_stock_counts_concurrency.py` (post racing checkouts, the same count posted four times, six opens at once, recounts racing the submit), 20/20 runs.
* 8c-2: `tests/integration/test_expiry_watch_concurrency.py` (a locked batch skipped not waited for, deductions during the job, 20 concurrent watches, 10 concurrent digests), 20/20 runs.
* 8b-1: `tests/integration/test_purchasing_concurrency.py` (racing deliveries on one order, 8 one-pack deliveries for 5 outstanding, the same Idempotency-Key six times at once, a delivery racing 30 checkouts, approve vs cancel), 20/20 runs.
