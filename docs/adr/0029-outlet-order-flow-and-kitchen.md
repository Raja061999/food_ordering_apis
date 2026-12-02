# 0029. Outlet order flow and the kitchen: accept / reject, KOTs per station, gap-free numbers, chef claim / assign

* Status: Accepted · Date: 2026-10-26 · Phase 7a (KDS = 7b, POS = 7c; payments stay on the mock simulation)
* Code:
  * `app/modules/orders/`:
    * `outlet.py`: staff queue, accept / reject / hand moves / staff cancel, the auto-reject job
    * `closing.py`: ONE "close an unfulfilled order" (customer cancel, reject, staff cancel, auto-reject)
    * `router_admin.py`
  * `app/modules/kitchen/`:
    * `states.py` (KOT State pattern), `numbering.py` (advisory lock), `routing.py` (stations)
    * `assignment.py` (Strategy), `commands.py` (Command + `command_log`), `tickets.py` (create / void / advance)
    * `service.py` (claim / start / done / void / reprint / priority, chefs, stations, routing)
    * `consumer.py` (`kitchen-kot`), `router_admin.py`
  * `workers/kitchen_worker.py`; scheduler job `orders.auto_reject` (+ `scripts/auto_reject_orders.py`)
  * migrations `0027` (tables, columns, CHECKs NOT VALID -> VALIDATE) / `0028` (two order indexes, CONCURRENTLY)
* Tests:
  * `tests/integration/test_kitchen.py`: the flow, reject + refund, staff cancel, auto-reject, duplicate / late
    events, commands, claim / ownership / void / reprint / priority, outlet scope + skill match;
  * `test_kitchen_concurrency.py`: SKIP LOCKED claims, gap-free numbering with rollbacks, accept vs cancel / modify,
    cancel vs done, auto-reject vs accept;
  * `test_kitchen_queries.py` (pinned statement counts); `tests/unit/test_kitchen_units.py` (State table, ONE writer,
    Hypothesis property of the order-follows-kitchen rule, pinned payloads);
  * 17 mutants, all killed (one only after a new test: INTERVIEW_STORIES 36).

## Context
SPEC Phase 7: "Order state machine, POS (Command), KOT (advisory-lock numbering, SKIP LOCKED pickup), kitchen, chef
assign/revoke (Strategy), KDS WebSocket"; "two workers never claim the same KOT"; "KOT (per-station, numbering,
reprint, void, priority)"; "chef (skills, roster, assign/revoke/auto-assign)". Phase 7 is split: 7a (this), 7b (KDS +
station capacity), 7c (POS). The order state machine (5c) already exists and is the only writer of `orders.status`.

## Decision

### 1. The outlet's side of an order (D1, D3)
* Staff, scoped to their outlet (`outlet_param="outlet_id"`; another outlet's order is 404):
  * **accept** PENDING -> CONFIRMED (`order:update_status`);
  * **reject** PENDING -> REJECTED with a reason;
  * **hand moves** CONFIRMED -> PREPARING -> READY -> DELIVERED. READY -> DELIVERED is the counter / own-fleet handover
    until riders exist (Phase 9);
  * **staff cancel** of an accepted order (CONFIRMED / PREPARING, `order:cancel`).
* Every move is the state machine's compare-and-set under the order row lock. An accept racing the customer's cancel
  or modify serialises on that row: whoever commits second gets 409. A modify can never land after an accept.
* Optional `expected_version` makes a stale screen a 409 STALE_VERSION instead of acting on it. Every staff write is
  audited.
* **Closing is ONE function** (`orders.closing.close_unfulfilled`), shared by the customer cancel (5c), reject, staff
  cancel and the auto-reject job:
  * stock released (port);
  * refund due = everything captured not yet refunded (derived, never accumulated);
  * the status CAS;
  * the event;
  * the coupon use released LAST (ReleaseReason ORDER_CANCELLED / ORDER_REJECTED).
* The refund itself is the 6a job's: card / UPI back to the gateway, the wallet part to the wallet.
* A rejected order keeps REJECTED when its money is back (6a D4: only CANCELLED becomes REFUNDED);
  `payment_status = REFUNDED` says the money is back.
* **Auto-reject (D3)** `orders.auto_reject`, every minute:
  * PENDING since `pending_at` older than `ORDER_ACCEPT_TIMEOUT_S` (default 600 s) -> REJECTED `ACCEPT_TIMEOUT`,
    actor SYSTEM, one transaction per order;
  * the scan takes no lock (`ix_orders_pending_since`, partial);
  * each order is re-checked under its row lock with the DB clock, so an accept that won the race is left alone.

### 2. KOTs are created when the outlet ACCEPTS (D2), by a consumer
* The accept writes `OrderConfirmed` (outbox, same transaction). The `kitchen-kot` consumer (`workers.kitchen_worker`,
  IdempotentDbConsumer) creates the tickets in ONE transaction with its dedupe marker.
* **Why not at placement** (SPEC's "OrderPlaced -> KOT"): a PENDING order can still be modified or cancelled (5c).
  Tickets made at placement would need reprinting or voiding on every change, and a kitchen would cook food that is
  then cancelled.
* **Ordering = COMMUTATIVE**, with a DB-state gate instead of a version skip:
  * the consumer locks the order and creates tickets only while it is CONFIRMED / PREPARING. An OrderConfirmed
    consumed after the order was cancelled creates nothing (tested, events delivered in reverse);
  * creation is idempotent per (order, station): `uq_kots_order_station` + "missing stations only". A redelivery
    whose marker was lost creates nothing (tested);
  * other order events are acknowledged without a transaction or a marker.

### 3. Station routing (D5)
* `product.station_code`, else its category's `station_code`, else MAIN.
* A code the outlet has no ACTIVE `kitchen_stations` row for falls back to MAIN, so a switched-off station never loses
  a ticket.
* MAIN needs no row and is reserved. Two queries whatever the order size.

### 4. Gap-free numbers per outlet per business day
* `pg_advisory_xact_lock(KOT_NUMBER, hash(outlet, local date))` -> `max(kot_no) + 1` -> INSERT, in the creating
  transaction.
* The business date is the outlet's local date (its IANA zone, DB clock).
* Read Committed gives each statement a fresh snapshot, so the max read AFTER the lock sees the previous holder's
  committed row. A rolled-back creator never stored its number, so nothing is lost and nothing is duplicated.
* `uq_kots_outlet_day_no` is the backstop: a bug fails loudly instead of duplicating.
* Rejected alternatives:
  * a SEQUENCE: gaps on every rollback; a KOT book must be continuous for audits;
  * a counter row per (outlet, day): the same serialisation plus a table and an upsert. The advisory key is free
    and released at COMMIT.
* Tested: 24 racing creators, every 5th rolling back after taking a number -> exactly 1..19, then the retried ones
  continue 20..24.

### 5. The KOT State machine (QUEUED -> IN_PROGRESS -> DONE, VOID)
* Same shape as the order machine: one class per status, ONE table in static_data, `transition()` = CAS on
  (status, version) + entry columns. An architecture test pins `update(Kot)` to `kitchen/states.py`.
* VOID only from an open ticket (a cooked one stays DONE: the order is cancelled instead). A void keeps its number.
* **The order follows its tickets** (`kitchen_targets`, a pure function, property-tested against the order table):
  * first ticket started -> PREPARING;
  * every non-void ticket DONE (at least one) -> READY.
  * A hand move already taken is skipped. A ticket change locks the ORDER first, then the ticket.
* Reprint (`print_count`, KotReprinted) and priority (NORMAL / HIGH / RUSH; the queue and the claim take higher
  first) are audited and emit kot.events.

### 6. Chefs: claim (SKIP LOCKED), auto-assign (Strategy), assign / revoke (Command) (D4)
* **Claim:** the next QUEUED, unassigned ticket of the chef's stations (their skills + MAIN; no skills = any),
  priority then age, `FOR UPDATE SKIP LOCKED LIMIT 1`.
  * Two chefs never get the same ticket, and nobody waits. Tested: 24 concurrent claims for 12 tickets -> 12 claimed,
    each once.
  * Without SKIP LOCKED it stays CORRECT but serial: a chef waits for whoever holds the head of the queue, then
    Postgres re-checks the row (taken) and moves on to the next. The first mutant "plain FOR UPDATE" SURVIVED the
    24-claim test for exactly that reason; a deterministic test now holds one ticket in an open transaction and
    requires the claim to return the next ticket within 3 s (killed).
* **Auto-assign** at creation (`KITCHEN_AUTO_ASSIGN`), with the strategy from `KITCHEN_ASSIGN_STRATEGY`:
  * `least_load` (default): the on-shift chef with the fewest open tickets;
  * `skill_match`: the least loaded among chefs who can cook the station.
  * It is a balancing HINT, not an invariant (no lock on chefs); the invariants live in the ticket row and the claim.
* **AssignChef / RevokeChef** are Commands: `execute()` returns its before / after, written to `command_log` with the
  audit row.
  * `undo()` puts the chef back only while the ticket still shows the command's `after` and is open, and only once
    (row lock on the command + `uq_command_log_undoes`). No redo: run the command again.
* A chef works their own tickets (an unassigned one they start becomes theirs). `kitchen:manage` at the outlet may work
  anyone's.

### 7. Lock order (CONCURRENCY.md)
* order row -> kot rows -> (stock, Phase 8) -> coupon row.
* KOT creation: order -> advisory number lock.
* The claim takes only a kot row and never waits for an order.
* Commands: command_log row -> kot row.
* Tested: a staff cancel racing a chef's "done" ends either VOID + CANCELLED or DONE + READY (409 for the cancel),
  never a deadlock.

## Consequences
* New process to deploy: `workers.kitchen_worker` (group `kitchen-kot`, metrics :59106). New job `orders.auto_reject`.
* An order that sits PENDING is now rejected after 10 minutes. Outlets must keep the staff queue open.
  `ORDER_ACCEPT_TIMEOUT_S` should exceed `ORDER_MODIFY_WINDOW_S` (300 s), so a customer can use the whole window.
* The kitchen depends on the consumer: if `kitchen-kot` lags, accepted orders have no tickets yet. Staff can still
  move the order by hand; consumer lag alerts (4a) cover it.
* Accept / start / done each add an audit row ("audit log on every admin write"), so the audit volume grows with
  kitchen throughput. audit_logs is partitioned in Phase 11 / 12.
