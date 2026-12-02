# 0031. POS (7c-1): cashier shifts, counter bills edited by undoable Commands, sent to the kitchen as POS orders

* Status: Accepted · Date: 2026-10-27 · Phase 7c-1 (payment, GST invoice, Z-report = 7c-2)
* Code:
  * `app/modules/pos/`:
    * `models.py` (pos_shifts, pos_cash_movements, pos_bills, pos_bill_lines), `states.py` (the bill table)
    * `commands.py` (AddItem, RemoveItem, ChangeQty, ApplyDiscount, HoldBill, ResumeBill, VoidBill)
    * `service.py` (the invoker, LIFO undo, shifts, send), `pricing.py` (counter pricing), schemas, router
  * `orders/builder.py`: `OrderDirector.build_pos_order` + the builder's POS branch
  * `orders/models.py`: POS columns + CHECKs; `orders/events.py`: OrderConfirmed carries channel / fulfilment / table
  * `orders/outlet.py`: staff cancel refuses POS orders
  * `static_data/pos.py`, `static_data/commands.py` (CommandKind shared with the kitchen)
  * migrations `0030` (tables, orders columns + CHECKs, command_log CHECK swap) / `0031` (uq_orders_pos_bill,
    CONCURRENTLY)
* Tests:
  * `tests/integration/test_pos.py`: the flow, stale screens, LIFO undo, hold / resume across cashiers, cap +
    permissions + outlet scope, voiding a sent bill, shifts and the drawer, sold-out lines;
  * `test_pos_concurrency.py`: two terminals on one bill, double open shift, double send, concurrent undos;
  * `test_pos_queries.py`: pinned counts; `tests/unit/test_pos_units.py`: registry, table, one writer, Director,
    Hypothesis property of counter pricing;
  * 15 mutants.

## Context
SPEC: "POS (walk-in/dine-in/takeaway, hold/resume, split payment, permissioned discounts, GST receipt, shifts,
Z-report)", "Command: POS actions (AddItem, RemoveItem, ApplyDiscount, HoldBill, VoidBill) ... with execute()/undo(),
stored in command_log", "Builder ... with a Director (build_pos_order(), build_online_order())", "UNIQUE partial
indexes for business rules (... one open POS shift per cashier)". 7c is split: 7c-1 (this) and 7c-2 (payment, GST
invoice with gap-free numbers per outlet / financial year, shift close + Z-report).

## Decision

### 1. A bill is a draft; "send to kitchen" turns it into an order (D1, D2)
* `pos_bills` + `pos_bill_lines` hold the sale while it is put together. It is editable only while OPEN;
  HELD = parked; SENT = it became an order; VOID = final.
* **Send** prices the bill and builds a POS order through `OrderDirector.build_pos_order`:
  * channel POS, fulfilment TAKEAWAY / DINE_IN (+ table), born **CONFIRMED** (the cashier is the outlet: no accept
    step);
  * no customer / address / saga, and no payment method until 7c-2;
  * it emits `OrderConfirmed` (aggregate_version 1, with channel and fulfilment), so 7a's KOT consumer, stations,
    chefs and the KDS work unchanged.
  * A second send answers the same bill and order (bill lock + `uq_orders_pos_bill`).
* **Why not a separate POS order table or kitchen path:** one order model means one kitchen, one KDS, one report source
  and one GST invoice path (7c-2). What a counter sale lacks (address, saga) is made optional ONLY for channel POS by
  `CHECK online_fields` / `pos_fields`, so an online order can never lose them.
* Dine-in "second round" = a new bill for the same table (a SENT bill is not edited: the kitchen already has it).

### 2. Commands with LIFO undo, one invoker
* Every change is a `PosCommand` (`execute()` returns what undo needs, `undo(params)`), run by `PosService.run`:
  * the bill row FOR UPDATE, then execute, then flush (ORM version CAS);
  * a `command_log` row (target_type `pos_bill`) and an audit row, in ONE transaction.
* **Undo is a stack:**
  * it undoes the bill's newest command that is neither an undo nor undone, and repeating goes further back;
  * command ids are UUIDv7 made under the bill lock, so id order is command order (created_at is the transaction's
    start time, not the lock order);
  * each undo re-checks its own precondition (the line it added still has its quantity, the bill is still HELD ...),
    otherwise 409 COMMAND_NOT_UNDOABLE;
  * a removed line comes back with its own line number (`next_line_no`: never reused);
  * a **void is never undone** (it may have cancelled an order).
* **Every command bumps the BILL's version**, also one that only changed a line (merging an add, a quantity), so a
  stale screen's `expected_version` sees line changes too. Found by the two-terminal test: line-only changes had left
  the version at 3 after 20 changes.
* Kitchen commands (7a) and POS commands share `command_log` and `CommandKind` (static_data.commands); each area has
  its own invoker.

### 3. Counter pricing = the online engine with a counter context
* `price_bill` reads the lines with the cart's batched loader (today's price, the outlet's overrides, availability,
  GST slab). `counter_snapshot` (pure, property-tested) builds the pricing inputs:
  * no delivery fee or minimum ("delivered" where it is sold), so the place of supply is the outlet's own state:
    intra-state CGST + SGST;
  * packaging only for TAKEAWAY;
  * the outlet counts as open when its status is ACTIVE: its online hours do not stop the counter.
* **The cashier's discount (D3)** is a one-off PERCENT rule run through the coupon engine:
  * allocated across lines by largest remainder, GST computed after it, half-up rounding recorded on the order;
  * it is never a `coupons` row; the order keeps `item_discount_paise` and no coupon id;
  * `pos:discount` up to `POS_MAX_DISCOUNT_BPS` (default 20 %), else 403 POS_DISCOUNT_LIMIT.
* An item that cannot be sold here is refused at add (409 PRODUCT_UNAVAILABLE). One that sells out after it was added
  shows `available=false`, and the bill cannot be sent (422 POS_BILL_BLOCKED).

### 4. Shifts
* A cashier opens a drawer at an outlet with an opening float (`pos:operate`). **One OPEN shift per cashier per
  outlet** is the partial UNIQUE index `uq_pos_shifts_open`; a double tap gets 409 (tested concurrently).
* Bills need the caller's open shift. Cash in / out entries (with a reason) go only into your own drawer, and
  CASH_OUT never takes more than the drawer is expected to hold.
* A held bill **resumed by another cashier moves to their shift**: whoever finishes the sale owns it in their
  Z-report (7c-2).

### 5. Voiding (D4)
* `pos:void` (managers; no drawer needed).
* OPEN / HELD: final.
* SENT and not paid (payment is 7c-2): the order is cancelled through the ONE closing path, and its open kitchen tickets
  are voided. Lock order: bill -> order -> tickets -> stock -> coupon.
* Once the food is READY / DELIVERED it can no longer be voided (409): returns need the refund / return workflow (SPEC
  extras).
* 7a's staff cancel refuses POS orders, so an order is never cancelled behind its bill's back. Nothing locks an order
  and then a bill.

## Consequences
* `orders` now holds counter sales: everything reading `customer_id` / `address` must allow NULL for POS. mypy found
  the five places; each is online-only and now says so.
* Reports (Phase 11) get one order table for both channels (`channel`, `fulfilment`).
* 7c-2 adds `payment_method` at settlement, split payments, the GST invoice and the Z-report on top of this; no change
  to bills or commands is expected.
