"""
PURPOSE:    The ONE path by which an existing order's payment becomes collected (9c-1, ADR 0043): a counter bill
            fully paid (POS settle), cash taken at the door by a rider (COD collection) or at the counter / by own
            fleet without a rider leg (COD handover). It decides the new payment status from a transition table and
            the new `captured_paise`, and refuses anything else (409 PAYMENT_NOT_CAPTURABLE).
LAYER:      modules / payments (domain, pure)
DEPENDS ON: static_data.payment_methods, orders.models
USED BY:    pos.payments (settle), delivery.cash (collect at DELIVERED), orders.outlet (COD hand move to DELIVERED)

WHY ONE PATH: an ONLINE / WALLET order is CREATED captured (5b-2 / 6b: no order exists before the money); only these
three moves change an existing order's status to "collected". Keeping the status rule and the captured amount in one
function means a COD order reaches the same status, and the same refund arithmetic, as any other paid order.
An architecture test asserts no other module assigns PaymentStatus.CAPTURED to an order.

RULES:
  - PENDING -> CAPTURED. A COD order whose wallet part was already partly / fully refunded (5c modify while PENDING)
    stays / becomes PARTIALLY_REFUNDED: its refunds are history, not undone by the cash.
  - `amount_paise` is added to captured_paise = the money the refund rules may give back (refund_due derives from it).
    COD cash counts (refunds of COD go to the wallet: REFUND_DESTINATION). The counter passes 0: a paid counter bill
    has no void and no refund job (7c-2 D4), so its captured amount stays 0 as before.
  - Anything already CAPTURED (a replay) or failed / voided -> PaymentNotCapturableError: never captured twice.
APPLY: callers holding the order row lock merge the returned values into their single UPDATE (the order state
machine's `also_set`), or assign them (`apply_capture`) before their flush.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.payment_methods import PaymentStatus
from app.core.exceptions import ConflictError
from app.modules.orders.models import Order

S = PaymentStatus
CAPTURE_TRANSITIONS: MappingProxyType[PaymentStatus, PaymentStatus] = MappingProxyType(
    {
        S.PENDING: S.CAPTURED,
        S.PARTIALLY_REFUNDED: S.PARTIALLY_REFUNDED,
        S.REFUNDED: S.PARTIALLY_REFUNDED,
    }
)


class PaymentNotCapturableError(ConflictError):
    code = ErrorCode.PAYMENT_NOT_CAPTURABLE


def capture_values(order: Order, amount_paise: int) -> dict[str, Any]:
    """The order's new payment columns for a collection of `amount_paise` (>= 0). The order row is locked."""
    if amount_paise < 0:
        raise ValueError("a capture never takes money back")
    current = PaymentStatus(order.payment_status)
    target = CAPTURE_TRANSITIONS.get(current)
    if target is None:
        raise PaymentNotCapturableError(f"This order's payment is {current}; it cannot be collected again.")
    return {"payment_status": target.value, "captured_paise": order.captured_paise + amount_paise}


def apply_capture(order: Order, amount_paise: int) -> None:
    """capture_values assigned to the (locked) ORM row: the caller's flush writes them."""
    for column, value in capture_values(order, amount_paise).items():
        setattr(order, column, value)
