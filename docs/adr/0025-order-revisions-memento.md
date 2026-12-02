# 0025. Order revisions as Memento, and their personal data

* Status: Accepted · Date: 2026-10-25 · Phase 5c
* Code:
  * `app/modules/orders/revisions.py` (`OrderMemento`, `RevisionHistory`, `diff`)
  * `orders/models.py` (`OrderRevision`)
  * `app/common/pii.py` (`ERASURE_ALLOWLIST`)
  * migration `0022`
* Tests:
  * `tests/integration/test_order_changes.py` (revisions list / detail / diff, the point kept in the revision)
  * `tests/unit/test_order_units.py` (diff; the allowlist equals the columns marked PII)
  * `tests/integration/test_order_crash.py` (a revision exists only with its modification)

## Context
A modification replaces the lines, totals, address and coupon amount of the order **in place**: the outlet,
invoices, reports and refunds read ONE current state, the order row. Support and the customer still need the
history ("what did I order first?", "why is the refund 50 rupees?"), and Phase 6 refunds are keyed by revision.

## Decision

### 1. Memento: the state BEFORE each modification
* `OrderMemento.capture(order, items, actor, reason)` is the originator's own snapshot:
  * the lines (every `order_items` column), the money columns and the full pricing breakdown + `pricing_hash`;
  * the address snapshot and the delivery point;
  * place of supply, the coupon's code and amounts, the payable and refund due;
  * the version it captured, who and why.
* `RevisionHistory` (the caretaker) stores it as `order_revisions` row `n`, in the modify's transaction, BEFORE the
  order row changes. It never interprets or updates a revision.
* Revision `n` = the order before modification `n`. The live order is the state after the last one.
* `GET /orders/{id}/revisions` lists them; `/revisions/{n}` returns `before`, `after` (revision n + 1, or the live
  order) and a **computed** diff: lines added / removed / changed (qty, unit price), money deltas, address changed,
  coupon before / after. The diff is computed, never stored: it cannot disagree with the two states.
* `revision_no` is bounded by `ORDER_MAX_MODIFICATIONS`. UNIQUE `(order_id, revision_no)` serves both reads.

### 2. No status-history row for a modify
* The status does not change. A PENDING -> PENDING row would be a self-transition that the status-history chain
  checks (each row's `from_status` = the previous row's `to_status`, never equal) would have to special-case.
* The revision row plus the `OrderModified` outbox event are the record of a modify.
* A cancel is a status change and writes history, through `OrderStateMachine`.

### 3. Personal data
* A revision keeps the address **text** (`address`) and **point** (`delivery_location`) as they were.
* The point is copied **in SQL**, from the order row to the revision row (a scalar subquery in the INSERT): it never
  enters Python, like everywhere else (coordinates are PII). Reads return the text without coordinates.
* Both columns are marked `info={"pii": True}` and listed in `app.common.pii.ERASURE_ALLOWLIST` (with the order's
  own `customer_name`, `address`, `delivery_location`).
* A unit test asserts that the allowlist is **exactly** the marked columns of `orders` and `order_revisions`, in
  both directions: a new PII column without the list fails, and so does a listed column without the mark.
* Retention follows ADR 0020 section 5: orders are financial records that carry their own snapshot. If the policy
  becomes "redact after N years", the job scrubs exactly the allowlist on both tables.

## Alternatives
* **Event sourcing** (the order = a fold over OrderPlaced / OrderModified): every reader (outlet, invoices,
  reports) would need a projection, and the projection IS the order row we already have. Rejected for one
  aggregate.
* **A full copy of the order per revision with a "current" flag:** two places hold "current", so every query and
  index must filter on it. Rejected: the live row stays the only current state.
* **Storing the diff instead of the state:** a diff needs the state it applies to, and replaying diffs to answer
  "what was the order at revision 2" breaks on the first bad diff. States are cheap here (a few lines of JSON).

## Consequences
* The revision is the key of Phase 6 refunds (`(order_id, revision)`). An admin edit (Phase 7) captures with actor
  ADMIN and its reason.
* `scripts/verify_orders.py` checks that revisions are 1..`modification_count` with no gap. It is tested against
  injected corruption.
