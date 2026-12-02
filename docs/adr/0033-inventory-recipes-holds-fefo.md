# 0033. Inventory (8a): ingredients and recipes, holds when an order is taken, FEFO deduction when cooking starts

* Status: Accepted · Date: 2026-11-06 · Phase 8a (8b: suppliers, purchase orders, GRN, wastage, transfers; 8c: counts,
  expiry / low-stock jobs, valuation, menu sold-out from stock)
* Code:
  * `app/modules/inventory/` (new):
    * `models.py` (items, recipe lines, stock, batches, holds, ledger), `recipes.py` (what lines use: ONE statement);
    * `strategies.py` (FEFO / FIFO Strategy), `stock.py` (InventoryStockPort + `Movements`);
    * `consumer.py` (`inventory-deduct`), `events.py` (StockLow), `service.py`, schemas, router.
  * `checkout/stock.py`: `stock_port()` returns the real adapter; `pos/service.py`: "send" holds the bill's ingredients.
  * `workers/inventory_worker.py`; `static_data/inventory.py`; migration `0034` (new tables + the ledger trigger).
* Tests:
  * `tests/integration/test_inventory.py` (5): catalogue, recipes, FEFO / FIFO adjustments; hold -> consume FEFO,
    exactly once; out of stock at checkout / modify / counter, release before cooking, consume after; low stock once
    per crossing, never below holds, optimistic reorder level; scope and the append-only ledger;
  * `test_inventory_concurrency.py` (4): 100 buyers / 10 portions, opposite line orders, consume vs adjust, the
    optimistic reorder level;
  * `test_inventory_queries.py` (pinned); `tests/unit/test_inventory_units.py` (Hypothesis properties).

## Context
SPEC:
* "inventory (BOM/recipe auto-deduct, FEFO batches, suppliers, PO, GRN, wastage, transfers, stock ledger, audit)";
* flagship (c) "Inventory: FEFO, optimistic locking, concurrency tests, low-stock events";
* "Pessimistic SELECT ... FOR UPDATE: ... stock decrement. Always lock in consistent order (id ASC)";
* "Optimistic version column on inventory ... @retry_on_conflict";
* "100 concurrent buyers on stock=10 -> exactly 10 succeed";
* "StockDeductionStrategy (FEFO / FIFO)"; "Consumers to build: ... inventory deduction".

The checkout saga (5b), order modify / cancel (5c), the outlet's reject / cancel (7a) and the POS void (7c) already
called a `StockPort` that tracked nothing. Phase 8 is split; this ADR is 8a, approved as D1-D8.

## Decision

### 1. What is tracked: ingredients + recipes; no recipe = not tracked (D1)
* `inventory_items` is the head-office ingredient catalogue, in whole base units (g / ml / pcs, never floats). Each
  item has a deduction rule.
* `recipe_lines` is the BOM: base units per ONE unit of a variant.
* A combo without its own recipe uses its components' recipes x their quantities.
* A variant with neither is **not tracked** and is always available, so inventory rolls out dish by dish without
  breaking the menu.
* What a set of lines needs is ONE statement (own recipes UNION ALL the combos' component recipes), whatever the
  number of lines.

### 2. Hold when the order is taken, consume when cooking starts (D2)
* **Hold:**
  * the saga's reserve step (key = the saga's `checkout:<saga id>`) or a counter "send" (`pos:<bill id>`) creates a
    `stock_holds` row with its lines and raises `inventory_stock.reserved`;
  * not enough available -> OUT_OF_STOCK (the saga compensates; the counter 409).
* **Consume:**
  * the `inventory-deduct` consumer (`workers.inventory_worker`) acts on OrderStatusChanged -> PREPARING (READY /
    OUT_FOR_DELIVERY / DELIVERED too, should one arrive first);
  * HELD -> CONSUMED: each line taken from batches by the item's rule; on_hand and reserved drop together.
* **Changes:** the order's hold follows modify (the delta: increases need stock). A cancel / reject / void before
  cooking **releases** it.
* **After cooking started:**
  * a cancel **consumes** the hold even if the consumer has not got there yet (the food was made);
  * the consumer then finds it spent;
  * nothing comes back to stock.
* **Gate:** the consumer is COMMUTATIVE with a DB-state gate (the hold's status under its row lock), so duplicates, late
  statuses and races with a cancel are no-ops.
* An order placed before 8a (no hold) that is modified into tracked lines gets a hold then.

### 3. Locks (D3, with one deviation)
* **Every quantity change** (hold, release, consume, adjust) locks the `inventory_stock` rows it touches FOR UPDATE,
  in ITEM-ID order (ONE statement):
  * 100 buyers on 10 portions serialise on the row: exactly 10 holds fit;
  * two orders listing the same two ingredients in opposite orders cannot deadlock (tested; `pg_stat_database
    .deadlocks` = 0).
* **Hold first, then stock rows** for release, replace and consume. Reserve creates a NEW hold after the rows. No cycle.
* **Optimistic** (no lock, ORM version CAS + `@retry_on_conflict`, 3 tries with jitter) for settings: the reorder
  level; item edits with `expected_version`.
* **Deviation from D3:** the plan said deduction would be optimistic with retries. It is pessimistic like the holds.
  * Consumption changes `reserved` on the very row every checkout locks; an optimistic write there would lose and
    retry under checkout load, and buy nothing over the lock it would race with.
  * Batches are written only under their stock row's lock, so their ORM version is a backstop: a StaleDataError there
    is a bug, not a race.

### 4. FEFO / FIFO as a Strategy, per ITEM (D4, deviation)
* `FefoStrategy`: use-by date first, undated last, then receipt.
* `FifoStrategy`: receipt order.
* Both are pure, with a Hypothesis property: a plan takes exactly the quantity, never more than a batch holds, in the
  rule's order.
* **Deviation:** the plan said "each outlet sets which one". The rule belongs to the item instead (chicken FEFO, rice
  FIFO in the same kitchen), which is how kitchens actually rotate stock.

### 5. Never negative (D5)
* CHECK `on_hand >= reserved >= 0`; a batch's remaining is 0..received; a ledger row's afters are >= 0.
* A manual adjustment that would leave less than open orders hold -> 409 STOCK_BELOW_RESERVED.

### 6. The ledger and StockLow (D6)
* **`stock_ledger`** gets one row per movement (OPENING / ADJUST_IN / ADJUST_OUT / HOLD / RELEASE / CONSUME, per batch
  for the ones that touch batches):
  * each row has on_hand / reserved deltas and the values after, a reference (hold / adjustment), the actor and a
    reason;
  * append-only for every role (trigger).
* **The books** (checked after every integration scenario):
  * the ledger's deltas replay to the stock row;
  * the last row's afters equal it;
  * the batches add up to on_hand;
  * HELD hold lines add up to reserved.
* **StockLow** goes on `foodapp.inventory.events.v1` (key: the stock row; aggregate_version = its version):
  * written in the transaction where AVAILABLE first drops below the reorder level;
  * once per crossing (`low_alerted`), re-armed when available is back at or above the level;
  * notifications (Phase 10) will consume it. (Purchase suggestions became a read in 8b-1: ADR 0034 section 8.)

### 7. Permissions, routes (D7)
* Existing codes only.
* **The catalogue and recipes** are shared by every outlet: writes need `recipe:manage` held GLOBALLY (head office, like
  products); reads need `inventory:read` at any outlet.
* **Stock routes** are outlet-scoped: `inventory:read` (list, one item with its batches, the ledger with keyset
  paging), `inventory:adjust` (adjustments, the reorder level).
* Every write is audited.

### 8. The menu (D8)
8a does not change availability on the menu. An order that cannot be held is refused at checkout / modify / send.
8c will derive sold-out from stock.

## Statement costs (pinned)
* **Untracked lines:**
  * checkout +1 (the recipe lookup);
  * modify +2 (the hold by key, the new lines' recipes);
  * cancel / reject +1 (the hold by key);
  * counter send +1.
* **Tracked:** a COD checkout costs 40 statements for 1 line and for 8 lines, +1 per extra DISTINCT ingredient (its
  stock row's UPDATE), never per line.
* **Admin reads:** stock list 3, item + batches 4, ledger 2.

## Consequences
* The four existing callers needed no change, apart from the counter's send, which now holds.
* **New worker:** `workers.inventory_worker` (:59109, Prometheus target). Its first start reads the topic from the
  earliest retained offset, like the billing worker. That is harmless: old orders have no holds, so the gate makes
  every event a no-op.
* **Not in 8a:** suppliers, POs, GRN with unit costs, wastage, transfers (8b); stock counts, expiry and low-stock
  jobs, valuation, menu sold-out (8c).
