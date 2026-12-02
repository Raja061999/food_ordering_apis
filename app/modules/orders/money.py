"""
PURPOSE:    The refund-due rule (5c, ADR 0024): what an order owes back is DERIVED from the money that moved, never
            accumulated across changes, so repeated modifies cannot double count.
LAYER:      modules / orders (domain, pure)
DEPENDS ON: stdlib only
USED BY:    orders.changes (every modify and cancel, under the order row lock), scripts/verify_orders.py, tests

RULES:
  - after a modify: max(captured - grand total, 0) - refunds already issued (never below 0)
    captured = everything paid electronically (the ONLINE capture + the wallet part, 6b); COD collects the rest
  - after a cancel: captured - refunds already issued (everything paid comes back)
  - COD orders capture only their wallet part (6b; the cash is collected at the door, Phase 9)
  Phase 6 issues refunds idempotently keyed by (order_id, revision) and raises refunds_issued_paise; the next
  modify / cancel then derives the remainder from the same formula.
"""

from __future__ import annotations


def refund_due_after_modify(captured_paise: int, total_paise: int, refunds_issued_paise: int) -> int:
    """`total_paise` = the order's GRAND total (6b: payable + the wallet part; the same as payable without a wallet)."""
    return max(max(captured_paise - total_paise, 0) - refunds_issued_paise, 0)


def refund_due_after_cancel(captured_paise: int, refunds_issued_paise: int) -> int:
    return max(captured_paise - refunds_issued_paise, 0)
