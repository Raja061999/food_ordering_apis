# 0036. Stock counts (8c-1): blind, no freezing, differences applied to today's stock, four eyes above a limit

* Status: Accepted · Date: 2026-11-10 · Phase 8c-1 (8c-2: expiry and low-stock jobs, par level, the valuation report;
  8c-3: menu sold-out from stock)
* Code:
  * `app/modules/inventory/counts.py` (`CountLifecycle` + open / record / submit / post / cancel / reads,
    `needs_review`);
  * `models.py` (stock_counts, stock_count_lines); `valuation.py` (`value_at_rate`); `events.py` (StockCounted);
  * schemas, router (7 routes); `static_data/inventory.py` (ledger kinds COUNT_IN / COUNT_OUT, batch source COUNT,
    CountStatus + COUNT_TRANSITIONS); config `INVENTORY_COUNT_REVIEW_PAISE`; migration `0037`.
* Tests: `tests/integration/test_stock_counts.py` (3), `test_stock_counts_concurrency.py` (4),
  `test_stock_counts_queries.py` (1, pinned), `tests/unit/test_stock_counts_units.py` (24, Hypothesis).

## Context
SPEC lists stock counts with inventory; 8a-8b made the system's quantity move with every order, goods receipt,
wastage and transfer. A physical count is how the books meet the shelf. Kitchens cannot stop cooking to count, and a
count typed by the person who also benefits from a missing kilo is the classic inventory fraud. Approved as D1-D6.

## Decision

### 1. A session with one live count per outlet (D1)
* `POST /outlets/{id}/inventory/counts {item_ids?, note?}` (`inventory:adjust`): FULL (every active item the outlet
  holds stock of) or a cycle count of chosen items (an item never stocked here may be counted: stock found). At most
  500 lines.
* ONE live (OPEN / SUBMITTED) count per outlet: a partial UNIQUE index, turned into 409 COUNT_ALREADY_OPEN by a
  savepoint. Two counts of the same item would apply its difference twice.

### 2. Blind, and nothing is frozen (D2)
* `PUT .../counts/{id}/lines [{item_id, counted_qty}]`: several people count at once; a recount overwrites. Each line
  stores the system quantity **at the moment it was counted** (`system_qty`), in the same statement.
* While OPEN, the API never shows `system_qty` or the variance: counters write down what they see. (Blind is a UX
  control against anchoring, not a secret: `inventory:read` shows stock anyway.)
* **Posting applies `counted - system_qty` to TODAY's stock**, not "set on hand to counted". A kilo cooked after the
  rice was counted is not resurrected; a delivery after the count is not lost.

### 3. A table-driven state machine (D3)
`OPEN -> SUBMITTED -> POSTED`, `OPEN | SUBMITTED -> CANCELLED` (`COUNT_TRANSITIONS`, `CountLifecycle.move`), as for
purchase orders and transfers. Submit needs every line counted (422 COUNT_INVALID) and fixes the lines: counting a
submitted count is 409.

### 4. Posting (D4)
* A loss is taken by the item's rule (FEFO / FIFO) as COUNT_OUT ledger rows, valued at batch cost (value before minus
  after: no drift). A gain is a new COUNT batch (no use-by date: unknown) as COUNT_IN, costed at the cost per unit of
  the newest costed batch **still on the shelf** (`value_at_rate`; the partial index of open batches serves it); none
  known -> no cost.
* Never below what open orders hold: 409 STOCK_BELOW_RESERVED naming the items. The invariant on_hand >= reserved
  stays; the manager posts after those orders cook, or recounts. (Clamping would silently lose the difference.)
* **Four eyes** (`INVENTORY_COUNT_REVIEW_PAISE`, default Rs 2,000): losses + gains at cost above the limit, OR any
  difference whose cost is unknown (its value is unbounded), must be posted by someone who neither opened, counted nor
  submitted it (403 COUNT_SELF_APPROVAL). The CHECK `four_eyes` backs the opener / submitter in the database; the
  counters are lines, so the API checks them. A small count (most daily cycle counts) can be posted by one person.
* The decision is made on the EXACT values, computed under the locks; a refused post rolls everything back.

### 5. Locks (D4)
* Counting takes the count row `FOR SHARE`: counters run in parallel, while submit / post / cancel take it
  `FOR UPDATE` and wait for them. `counted_at` and `submitted_at` are `clock_timestamp()`, so "no line changed after
  submit" is checkable (and tested).
* Posting locks the count row first, then the outlet's stock rows in item-id order (the order of holds and
  consumption). No other path locks a stock row and then a count: no cycle.

### 6. Events and reads (D5)
`StockCounted` (key = the count, aggregate_version = its version; totals, needs_review, the lines that moved) on
`foodapp.inventory.events.v1`. Reads: the outlet's counts (keyset, `status` filter), one count with its lines. No
consumer yet (8c-2 valuation, Phase 11 reports).

## Statement costs (pinned)
* Open 12; record 8 whatever the number of lines (ONE `UPDATE ... FROM (VALUES ...)` with the system quantity read in
  a scalar subquery); submit 10; cancel 9.
* Post 19 for one losing item, 25 for lose + find + lose: per item, its batch SELECT and the version-CAS UPDATEs of its
  stock row and batches (as in 8b-2); the lines' results are one `UPDATE ... FROM (VALUES)`.
* Reads: a count 3, the list 2.

## Consequences
* A count of opening stock (no cost) needs four eyes whenever it moves anything. Intended: unknown value is not small.
* Downgrade of 0037 drops the new tables; COUNT batches and ledger rows stay, readable under the 8b-2 CHECKs put back
  NOT VALID.
* **Not in 8c-1 (extension points):** RECOUNT (send a submitted count back: a COUNT_TRANSITIONS row), count sheets
  (PDF / CSV), scheduled recurring counts, barcode scanning.
