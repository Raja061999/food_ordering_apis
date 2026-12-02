"""
PURPOSE:    What stock on the shelf is worth (Phase 8b-1, ADR 0034): a batch carries what it COST in total (a GRN
            line), never a per-gram price, so the value of what is left is remaining x cost / received, rounded ONCE
            (half up) at the end. Integer arithmetic only.
LAYER:      modules / inventory (domain, pure)
DEPENDS ON: stdlib only
USED BY:    inventory.schemas (BatchOut.value_paise), stock (Taken), transfers, counts (8c-1: a found batch's
            cost); 8c-2 valuation report

RULES (Hypothesis properties in tests/unit/test_purchasing_units.py):
  - a full batch is worth exactly its cost; an empty one 0; an unknown cost (opening / adjustment) is None;
  - the value never goes up as stock is taken (monotone) and never exceeds the cost.
"""

from __future__ import annotations


def batch_value(qty_remaining: int, qty_received: int, cost_paise: int | None) -> int | None:
    """remaining x cost / received, rounded half up (integers only: no float ever touches money)."""
    if cost_paise is None:
        return None
    if qty_received <= 0 or not 0 <= qty_remaining <= qty_received or cost_paise < 0:
        raise ValueError("a batch has 0 <= remaining <= received, received > 0 and a cost >= 0")
    return (2 * qty_remaining * cost_paise + qty_received) // (2 * qty_received)


def value_at_rate(qty: int, cost_paise: int, qty_received: int) -> int:
    """
    `qty` units at a batch's cost per unit (8c-1: what stock FOUND by a count costs), rounded half up once. Unlike
    batch_value, qty may exceed what that batch received.
    """
    if qty < 0 or qty_received <= 0 or cost_paise < 0:
        raise ValueError("qty >= 0, received > 0 and a cost >= 0")
    return (2 * qty * cost_paise + qty_received) // (2 * qty_received)
