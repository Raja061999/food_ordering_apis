"""
PURPOSE:    Standard order cancellation / rejection reasons (who may pick each one).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    order cancel/reject flows (Phases 5 and 7), reports
"""

from __future__ import annotations

from enum import StrEnum


class CancellationReason(StrEnum):
    """Reason codes stored on cancelled/rejected orders."""

    CUSTOMER_CHANGED_MIND = "CUSTOMER_CHANGED_MIND"
    ORDERED_BY_MISTAKE = "ORDERED_BY_MISTAKE"
    DELIVERY_TOO_LATE = "DELIVERY_TOO_LATE"
    ITEM_OUT_OF_STOCK = "ITEM_OUT_OF_STOCK"
    OUTLET_CLOSED = "OUTLET_CLOSED"
    PAYMENT_NOT_RECEIVED = "PAYMENT_NOT_RECEIVED"  # auto-cancel job
    ADDRESS_NOT_SERVICEABLE = "ADDRESS_NOT_SERVICEABLE"
    SUSPECTED_FRAUD = "SUSPECTED_FRAUD"
    OTHER = "OTHER"


CUSTOMER_REASONS: frozenset[CancellationReason] = frozenset(
    {
        CancellationReason.CUSTOMER_CHANGED_MIND,
        CancellationReason.ORDERED_BY_MISTAKE,
        CancellationReason.DELIVERY_TOO_LATE,
        CancellationReason.OTHER,
    }
)

# 7a: what staff may give when they cancel an order the outlet already accepted (CONFIRMED / PREPARING)
STAFF_CANCEL_REASONS: frozenset[CancellationReason] = frozenset(
    {
        CancellationReason.ITEM_OUT_OF_STOCK,
        CancellationReason.OUTLET_CLOSED,
        CancellationReason.ADDRESS_NOT_SERVICEABLE,
        CancellationReason.SUSPECTED_FRAUD,
        CancellationReason.OTHER,
    }
)
