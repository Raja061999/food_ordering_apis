"""
PURPOSE:    Purchasing reference data (Phase 8b-1, ADR 0034): purchase-order statuses and their transition table,
            the statuses that still expect goods, and the limits of a purchase order.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.purchasing (models, orders, receiving, suggestions, schemas), migration 0035

RULES:
  - prices are per PACK in whole paise (never per gram: Rs 45 / kg is 4.5 paise a gram); a pack is a whole number of
    the item's base unit (g / ml / pcs). A line's base quantity = packs x pack_size.
  - four eyes: whoever created or submitted an order never approves or rejects it (403; CHECK four_eyes in the DB).
  - goods are received only against an APPROVED / PARTIALLY_RECEIVED order, never above what is still outstanding.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class PoStatus(StrEnum):
    """Lifecycle of a purchase order."""

    DRAFT = "DRAFT"  # being written (lines editable)
    SUBMITTED = "SUBMITTED"  # waiting for an approver
    APPROVED = "APPROVED"  # sent to the supplier; goods may be received
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"  # some goods in, more expected
    RECEIVED = "RECEIVED"  # every line received in full
    CLOSED = "CLOSED"  # a short delivery accepted as final
    REJECTED = "REJECTED"  # the approver said no
    CANCELLED = "CANCELLED"  # withdrawn before any goods arrived


S = PoStatus
PO_TRANSITIONS: MappingProxyType[PoStatus, frozenset[PoStatus]] = MappingProxyType(
    {
        S.DRAFT: frozenset({S.SUBMITTED, S.CANCELLED}),
        S.SUBMITTED: frozenset({S.APPROVED, S.REJECTED, S.CANCELLED}),
        S.APPROVED: frozenset({S.PARTIALLY_RECEIVED, S.RECEIVED, S.CANCELLED}),
        S.PARTIALLY_RECEIVED: frozenset({S.PARTIALLY_RECEIVED, S.RECEIVED, S.CLOSED}),
        S.RECEIVED: frozenset(),
        S.CLOSED: frozenset(),
        S.REJECTED: frozenset(),
        S.CANCELLED: frozenset(),
    }
)
TERMINAL_PO_STATUSES: frozenset[PoStatus] = frozenset(s for s, nxt in PO_TRANSITIONS.items() if not nxt)
RECEIVABLE_PO_STATUSES: frozenset[PoStatus] = frozenset({S.APPROVED, S.PARTIALLY_RECEIVED})
# still expecting goods: counted as "on order" by the reorder suggestions (submitted = probably coming)
ON_ORDER_PO_STATUSES: frozenset[PoStatus] = frozenset({S.SUBMITTED, S.APPROVED, S.PARTIALLY_RECEIVED})

MAX_PO_LINES = 100
MAX_PACKS = 100_000  # per line: a typo guard, not a business limit
MAX_PACK_SIZE = 1_000_000  # base units in one pack (1 t of grams)
MAX_PACK_PRICE_PAISE = 10_000_000  # Rs 1 lakh a pack
# Reorder suggestion (8b-1 heuristic until 8c adds a par level): top the item back up to TWICE its reorder level.
SUGGESTION_TARGET_FACTOR = 2
