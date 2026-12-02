"""
PURPOSE:    Payment methods, payment/refund statuses, and which channel may use which method.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    checkout (Phase 5), payments + refunds (Phase 6), POS (Phase 7), reports (payment-mode split)

RULE: split payments combine methods; WALLET is always debited first, the remainder goes to the second method.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class PaymentMethod(StrEnum):
    """How (part of) an order is paid."""

    COD = "COD"  # cash on delivery, settled by the rider (Phase 9)
    ONLINE = "ONLINE"  # gateway (mock/Razorpay/Stripe behind PaymentGateway)
    WALLET = "WALLET"
    CASH = "CASH"  # POS counter
    CARD = "CARD"  # POS terminal
    UPI = "UPI"  # POS QR / collect
    SPLIT = "SPLIT"  # 7c-2: a counter sale paid with more than one tender (the tenders: pos_payments)


class PaymentStatus(StrEnum):
    """Lifecycle of one payment attempt."""

    CREATED = "CREATED"
    PENDING = "PENDING"  # awaiting gateway webhook
    AUTHORIZED = "AUTHORIZED"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    VOIDED = "VOIDED"  # saga compensation before capture
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"


class RefundStatus(StrEnum):
    """Lifecycle of one refund."""

    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


class SalesChannel(StrEnum):
    """Where the order was placed."""

    ONLINE = "ONLINE"  # customer app/web
    POS = "POS"  # cashier (walk-in / dine-in / takeaway)


METHODS_BY_CHANNEL: MappingProxyType[SalesChannel, frozenset[PaymentMethod]] = MappingProxyType(
    {
        SalesChannel.ONLINE: frozenset({PaymentMethod.COD, PaymentMethod.ONLINE, PaymentMethod.WALLET}),
        SalesChannel.POS: frozenset({PaymentMethod.CASH, PaymentMethod.CARD, PaymentMethod.UPI, PaymentMethod.WALLET}),
    }
)

# Refunds go back to the source; COD/CASH refunds are credited to the wallet instead (no cash handling).
REFUND_DESTINATION: MappingProxyType[PaymentMethod, PaymentMethod] = MappingProxyType(
    {
        PaymentMethod.ONLINE: PaymentMethod.ONLINE,
        PaymentMethod.WALLET: PaymentMethod.WALLET,
        PaymentMethod.COD: PaymentMethod.WALLET,
        PaymentMethod.CASH: PaymentMethod.WALLET,
        PaymentMethod.CARD: PaymentMethod.CARD,
        PaymentMethod.UPI: PaymentMethod.UPI,
    }
)

# Statuses after which money has definitely moved (used by reconciliation).
SETTLED_STATUSES: frozenset[PaymentStatus] = frozenset(
    {PaymentStatus.CAPTURED, PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUNDED}
)
