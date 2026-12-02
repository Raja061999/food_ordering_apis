# 0034. Purchasing (8b-1): suppliers, purchase orders with four-eyes approval, goods received as costed batches

* Status: Accepted · Date: 2026-11-09 · Phase 8b-1 (8b-2: wastage, transfers between outlets; 8c: counts, expiry
  and low-stock jobs, valuation report, menu sold-out from stock)
* Code:
  * `app/modules/purchasing/` (new):
    * `models.py` (suppliers, supplier items, purchase orders + lines, goods receipts + lines);
    * `suppliers.py` (the head-office list), `orders.py` (`PoLifecycle` state machine + `PurchaseOrderService`);
    * `receiving.py` (GRN), `suggestions.py` (reorder suggestions), `events.py` (GoodsReceived), schemas, router.
  * `inventory/valuation.py` (what a batch is worth); `inventory/stock.py` (`Movements.add_batch(cost_paise=)`).
  * `static_data/purchasing.py` (statuses, PO_TRANSITIONS, limits); `static_data/inventory.py` (GRN ledger kind and
    batch source); migration `0035`.
* Tests:
  * `tests/integration/test_purchasing.py` (6): suppliers + one preferred per item; lifecycle, four eyes (API + DB),
    versions, scope; receipts -> costed batches, books + valuation, last price, GoodsReceived; refusals and the
    Idempotency-Key; StockLow re-arm + suggestions; append-only receipts, inactive suppliers;
  * `test_purchasing_concurrency.py` (5): racing deliveries on one order, 8 one-pack deliveries for 5, the same key
    six times at once, a delivery racing 30 checkouts on the same ingredient, approve vs cancel;
  * `test_purchasing_queries.py` (pinned); `tests/unit/test_purchasing_units.py` (transition table, Hypothesis
    properties of valuation and suggestions).

## Context
SPEC: "inventory (... suppliers, PO, GRN, wastage, transfers, stock ledger, audit)"; "8. Inventory ..., suppliers,
purchase, recipes". The default roles already separate who raises an order (INVENTORY_MANAGER: `purchase:manage`) from
who approves it (OUTLET_MANAGER: `purchase:approve`); the permission codes existed since Phase 2a. 8a left a per-gram
`unit_cost_paise` on batches for "8b: from the GRN". Phase 8b was split into 8b-1 (this ADR, approved as D1-D8) and
8b-2.

## Decision

### 1. Suppliers are a head-office list (D1)
* `suppliers`: code (unique), name, optional GSTIN (format CHECK), contact, payment terms (0-180 days), active.
* `supplier_items`: what a supplier supplies: pack size (base units), last price per pack, preferred. ONE preferred
  supplier per item (partial UNIQUE index); naming a new one un-prefers the old one in the same transaction (two at
  once: one 409).
* Writes need `supplier:manage` held GLOBALLY (like recipes); reads `inventory:read` at any outlet.
* Contact details are business PII: returned to staff, never in audit snapshots or logs.

### 2. A purchase order: one outlet, one supplier, four eyes (D2)
* `PO_TRANSITIONS` is the only list of legal moves (`PoLifecycle.move` the only status change, a State machine):
  DRAFT -> SUBMITTED -> APPROVED / REJECTED; APPROVED -> PARTIALLY_RECEIVED -> RECEIVED or CLOSED (short, accepted);
  CANCELLED from DRAFT / SUBMITTED / APPROVED (before any goods).
* `purchase:manage` creates, edits (DRAFT only), submits, cancels, closes, receives; `purchase:approve` approves /
  rejects (a note required to reject), at the order's outlet.
* **Four eyes:** the decider is neither the creator nor the submitter. 403 PURCHASE_SELF_APPROVAL in the service;
  CHECK `four_eyes` (`decided_by <> requested_by AND decided_by IS DISTINCT FROM created_by`) in the DB. No exception
  for SUPER_ADMIN (as with wallet adjustments).
* Every change names the version the caller saw (409 STALE_VERSION) and locks the order FOR UPDATE first.
* Numbers `PO-000123` come from a sequence (gaps allowed: not a tax document).

### 3. Prices per pack; a batch carries its total cost (D3)
* A line is `packs` x `pack_size` base units at `price_per_pack_paise`. A per-gram integer cannot hold Rs 45 / kg (4.5
  paise a gram), so 0035 replaces 8a's always-NULL `unit_cost_paise` with `cost_paise` (BIGINT): what the WHOLE batch
  cost.
* Value of what is left = remaining x cost / received, rounded ONCE half up (`inventory.valuation.batch_value`,
  integers only; Hypothesis: a full batch is worth its cost, monotone, never above it). Shown per batch on the stock
  screen; the valuation report is 8c.

### 4. Goods received (GRN) (D4)
* Against an APPROVED / PARTIALLY_RECEIVED order, one or more deliveries. Each line: packs, the price actually charged
  (default: the order's; both kept, the variance shown), use-by date, supplier batch code.
* **Refused:** above what a line has outstanding (409 GRN_OVER_RECEIPT; CHECK `packs_received <= packs_ordered`
  backs it), a FEFO item without a use-by date, goods already past it in the outlet's local date (422 GRN_INVALID),
  an order in another state (409 INVALID_STATE_TRANSITION).
* **One transaction:** the receipt; per line ONE batch (source GRN, its cost) + ONE GRN ledger row; the order's
  received packs, total and status; the supplier's last price per pack (one upsert); StockLow re-armed where goods
  brought available back up; `GoodsReceived` on the outbox; the audit row.
* **Locks:** the order row, then the stock rows in item-id order (`Movements.lock`). Nothing locks a stock row and then
  an order, so there is no cycle with checkouts (hold -> stock rows) or adjustments (stock rows only). Tested: a
  delivery racing 30 checkouts, `pg_stat_database.deadlocks` unchanged.
* **Append-only:** goods receipts and their lines refuse UPDATE / DELETE for every role (trigger); a receipt is
  written complete (its total computed before the INSERT).

### 5. The Idempotency-Key of a receipt (D4, deviation)
* The plan said "the existing middleware". There is none: the store in `checkout.idempotency` is keyed by CUSTOMER
  (FK), so it cannot hold an admin's key. Instead the receipt row IS the key record: UNIQUE (order, key) + the sha256
  of the canonical body, born in the same transaction as the goods.
* Same key + same body: the stored receipt (`replayed: true`, 3 statements, nothing written, no audit row). Same key +
  another body: 409 IDEMPOTENCY_KEY_REUSED. A duplicate that waited on the order's lock re-checks the key under it and
  replays the winner's receipt (the waiter's transaction is rolled back: no audit row).

### 6. Scope (D5)
The permission is checked at the order's outlet; an order seen through another outlet's path is 404 (head office) or
403 (that outlet's staff).

### 7. GoodsReceived (D6)
`foodapp.inventory.events.v1`, key = the order, aggregate_version = the order's version (its row is locked by the
writer). Payload: receipt, order number, outlet, supplier, status, total, per line item / batch / qty / cost / expiry.
No consumer in 8b-1 (the 8c valuation and the Phase 11 reporting read model will).

### 8. Reorder suggestions are a read (D7, changes ADR 0033's note)
* ADR 0033 said a purchase-suggestion consumer of StockLow would come in 8b. Instead
  `GET /outlets/{id}/inventory/reorder-suggestions` computes on demand (always current, ONE statement): items below
  their reorder level, what is on order (packs outstanding on SUBMITTED / APPROVED / PARTIALLY_RECEIVED orders), the
  preferred ACTIVE supplier, its pack and last price.
* Heuristic until 8c adds a par level: top up to twice the reorder level; packs = ceil(need / pack size).

## Statement costs (pinned)
* A receipt: 23 statements for one line, +1 per extra distinct item (its stock row's version-CAS UPDATE); batches,
  ledger rows, order-line updates and receipt lines are batched; prices ONE upsert. A replay: 3.
* Reads: an order with its lines 3, the list 2, the suggestions 2.

## Consequences
* No change to checkout, holds or consumption: GRN batches are ordinary batches to FEFO / FIFO.
* The downgrade of 0035 drops the purchasing tables and the cost column; GRN batches and ledger rows stay readable
  under the 8a CHECKs put back NOT VALID (the ledger is append-only and never rewritten).
* **Not in 8b-1:** wastage and transfers (8b-2); supplier invoices / payables and the PO PDF (later phases); a "sent to
  supplier" status (an extension point of PO_TRANSITIONS).
