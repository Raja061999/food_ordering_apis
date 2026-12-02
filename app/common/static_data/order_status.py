"""
PURPOSE:    Order statuses and the allowed-transition table (source of truth for the Order State pattern).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules/orders (5b: placement, OrderPort, order history), order states (Phase 7), modify (5c), reports

RULE: a customer can modify an order ONLY while it is PENDING (CUSTOMER_MODIFIABLE).
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class OrderStatus(StrEnum):
    """Lifecycle states of an order."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    PREPARING = "PREPARING"
    READY = "READY"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    REFUNDED = "REFUNDED"
    FAILED_DELIVERY = "FAILED_DELIVERY"


S = OrderStatus
ORDER_TRANSITIONS: MappingProxyType[OrderStatus, frozenset[OrderStatus]] = MappingProxyType(
    {
        S.PENDING: frozenset({S.CONFIRMED, S.CANCELLED, S.REJECTED}),
        S.CONFIRMED: frozenset({S.PREPARING, S.CANCELLED}),
        S.PREPARING: frozenset({S.READY, S.CANCELLED}),
        # READY -> DELIVERED covers takeaway / dine-in pickup with no rider leg.
        S.READY: frozenset({S.OUT_FOR_DELIVERY, S.DELIVERED}),
        S.OUT_FOR_DELIVERY: frozenset({S.DELIVERED, S.FAILED_DELIVERY}),
        S.DELIVERED: frozenset({S.REFUNDED}),
        S.CANCELLED: frozenset({S.REFUNDED}),
        S.REJECTED: frozenset({S.REFUNDED}),
        S.FAILED_DELIVERY: frozenset({S.OUT_FOR_DELIVERY, S.REFUNDED}),
        S.REFUNDED: frozenset(),
    }
)

TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(s for s, nxt in ORDER_TRANSITIONS.items() if not nxt)
CUSTOMER_MODIFIABLE: frozenset[OrderStatus] = frozenset({S.PENDING})
# OPEN: the order still needs the outlet, a rider or money to move; account deletion waits for these (5b OrderPort).
CLOSED_STATUSES: frozenset[OrderStatus] = frozenset({S.DELIVERED, S.CANCELLED, S.REJECTED, S.REFUNDED})
OPEN_STATUSES: frozenset[OrderStatus] = frozenset(OrderStatus) - CLOSED_STATUSES
# "first order only" coupons: an order counts as a prior order unless it never happened (cancelled / rejected).
NOT_A_PRIOR_ORDER: frozenset[OrderStatus] = frozenset({S.CANCELLED, S.REJECTED})


def can_transition(current: OrderStatus, target: OrderStatus) -> bool:
    """True when `current -> target` is an allowed edge."""
    return target in ORDER_TRANSITIONS[current]
