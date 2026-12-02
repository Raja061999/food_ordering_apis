# 0035. Wastage and transfers between outlets (8b-2): valued at cost, a state machine, not a saga

* Status: Accepted · Date: 2026-11-09 · Phase 8b-2 (8c: stock counts, expiry and low-stock jobs, the valuation
  report, menu sold-out from stock)
* Code:
  * `app/modules/inventory/wastage.py` (record, list + totals), `transfers.py` (`TransferLifecycle` + dispatch /
    receive / cancel / reads, `split()`);
  * `models.py` (wastage_entries, stock_transfers, stock_transfer_lines, stock_transfer_portions);
  * `stock.py` (`Movements.take` returns what it took and its value; `take_batch`, `give_back`; `add_batch(received_at=)`);
  * `events.py` (WastageRecorded, TransferDispatched / Received / Cancelled), schemas, router (7 routes);
  * `static_data/inventory.py` (ledger kinds WASTAGE / TRANSFER_OUT / TRANSFER_IN, batch source TRANSFER_IN,
    WasteReason, TransferStatus + TRANSFER_TRANSITIONS); migration `0036`.
* Tests: `tests/integration/test_stock_moves.py` (5), `test_stock_moves_concurrency.py` (5),
  `test_stock_moves_queries.py` (2, pinned), `tests/unit/test_stock_moves_units.py` (14, Hypothesis).

## Context
SPEC: "inventory (... wastage, transfers, stock ledger, audit)". 8a holds and consumes stock under the stock row lock
(item-id order); 8b-1 brought costed, dated batches from goods receipts. The permission codes `inventory:wastage`
(kitchen / inventory managers) and `inventory:transfer` (inventory managers) existed since Phase 2a. Approved as
D1-D6.

## Decision

### 1. Wastage (D1)
* `POST /outlets/{id}/inventory/stock/{item}/wastage {qty, reason, note?, batch_id?}` (`inventory:wastage`): taken by
  the item's rule, or from ONE named batch (the expired one). Reasons: EXPIRED, SPOILED, DAMAGED, OVERCOOKED, OTHER;
  TRANSIT_LOSS is written only by a short transfer receipt (422 if typed in).
* Never below what open orders hold (409 STOCK_BELOW_RESERVED), read under the stock row lock.
* **Value at cost without drift:** what a batch gives = its value before minus its value after (both rounded by
  `batch_value`), so the sum of what left plus what is left always equals the batch's value. Stock with no known cost
  (opening stock, adjustments) is counted in `unvalued_qty`, never silently as zero.
* `wastage_entries` is append-only (trigger); one WASTAGE ledger row per batch touched; StockLow; WastageRecorded.
* `GET .../wastage` lists entries (keyset) with the value per reason over the same filter. No quantity total: items
  differ in unit (g / ml / pcs). The wastage report proper is Phase 11.

### 2. Transfers: dispatch, then receive or cancel (D2)
* **Dispatch** (`inventory:transfer` at the source, Idempotency-Key required): stock leaves by each item's rule,
  never below what is held. Every source batch's part becomes a PORTION carrying its use-by date, its ORIGINAL arrival
  time and its cost share (the same before-minus-after value). The transfer is IN_TRANSIT. TRANSFER_OUT ledger rows.
* **Receive** (`inventory:transfer` at the destination): items that arrived short are listed, the rest arrived in
  full. Each portion's arrived part becomes a destination batch with the same use-by date and arrival time (FIFO
  order carries on) and its share of the cost. **What is short is the stock that would have gone last** (earliest
  use-by first). The shortfall is a TRANSIT_LOSS wastage entry of the **source**, valued at cost.
* **Cancel** (the source, while IN_TRANSIT): every portion goes back into the batch it came from.
* **Value is conserved:** value out of the source = value into the destination + the transit loss, exactly (tested
  after every scenario). Each end can only do its own step (the other end's path answers 404).

### 3. A state machine, not a saga (D3)
* `TRANSFER_TRANSITIONS` + `TransferLifecycle.move()`, as for purchase orders.
* A saga orchestrates steps that cannot share a transaction and compensates them automatically on failure. Here every
  step is ONE local transaction in one database, and the "undo" (cancel) is a person's decision made later, not a
  compensation. The checkout saga (ADR 0021) remains the project's saga.

### 4. Locks (D2)
* Every step locks ONE outlet's stock rows in item-id order (`Movements.lock`); receive / cancel lock the transfer row
  FIRST. No cross-outlet lock, no cycle with holds (hold -> stock rows) or goods in (order -> stock rows).
* A dispatch re-checks its key under the stock row locks BEFORE checking stock (a duplicate that waited must replay
  the winner's transfer, not see the stock the winner took and answer "not enough"); `uq_stock_transfers_from_key`
  is the backstop (a savepoint turns its violation into a replay / 409).
* Every status change sets its actor in the same step (CHECKs `received_has_receiver`, `cancelled_has_canceller`).

### 5. Events (D4)
`WastageRecorded` (key = the entry), `TransferDispatched` / `TransferReceived` / `TransferCancelled` (key = the
transfer, aggregate_version = its version under its row lock) on `foodapp.inventory.events.v1`. `TransferCancelled`
was not in the plan; it makes the transfer's stream complete. No consumer yet (8c valuation, Phase 11 reports).

### 6. Reads (D5)
An outlet's transfers (`direction=in|out|all`), one transfer with its lines and portions (either end).

## Statement costs (pinned)
* Wastage: 13 + 1 per batch it takes from (that batch's version-CAS UPDATE).
* Dispatch 24 for one ingredient (three batches), +5 per extra one; replay 5. Receive 22 / 23 and cancel 18 / 22 for
  1 / 3 ingredients. Reads: one transfer 4, the list 2, wastage + totals 3.
* The per-row UPDATEs (stock rows, batches) are the ORM's optimistic version check, one statement per row; a single
  `UPDATE ... FROM (VALUES ...)` with the version in its WHERE is a Phase 12 option if batch counts grow.

## Consequences
* 8a's `Movements.take` now returns what it took (callers that ignore it are unchanged).
* Downgrade of 0036 drops the new tables; TRANSFER_IN batches and the new ledger rows stay, readable under the 8b-1
  CHECKs put back NOT VALID.
* **Not in 8b-2:** an approval step for large wastage (an extension point), transfer documents / delivery notes, a
  driver step (PICKED_UP: an extension point of TRANSFER_TRANSITIONS).
