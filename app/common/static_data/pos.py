"""
PURPOSE:    POS reference data (7c, ADR 0031 / 0032): fulfilment types, bill statuses and their transition table, shift
            statuses, cash movement kinds, counter tenders and their payment statuses (7c-2).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.pos (models, states, service, commands, router), orders.models (fulfilment), migration 0030

RULES:
  - a bill is EDITABLE only while OPEN; HELD is parked (resume -> OPEN); SENT = it became an order (the kitchen has
    it) and takes payments; PAID = fully paid, invoiced, final; VOID is final.
  - a SENT bill is voided only while it has no CAPTURED or PENDING payment (D4: no void after payment).
  - a counter sale is priced like an online order (the same engine) with no delivery fee and the outlet's own state as
    the place of supply; packaging only for TAKEAWAY.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class Fulfilment(StrEnum):
    """How an order reaches the customer (orders.fulfilment)."""

    DELIVERY = "DELIVERY"  # every online order (Phase 9: riders)
    TAKEAWAY = "TAKEAWAY"  # POS: walk-in, packed
    DINE_IN = "DINE_IN"  # POS: at a table


POS_FULFILMENTS: frozenset[Fulfilment] = frozenset({Fulfilment.TAKEAWAY, Fulfilment.DINE_IN})


class BillStatus(StrEnum):
    OPEN = "OPEN"
    HELD = "HELD"
    SENT = "SENT"
    PAID = "PAID"  # 7c-2: fully paid (the invoice is issued in the same transaction)
    VOID = "VOID"


B = BillStatus
BILL_TRANSITIONS: MappingProxyType[BillStatus, frozenset[BillStatus]] = MappingProxyType(
    {
        B.OPEN: frozenset({B.HELD, B.SENT, B.VOID}),
        B.HELD: frozenset({B.OPEN, B.VOID}),
        B.SENT: frozenset({B.PAID, B.VOID}),  # VOID before any payment (D4): the order cancelled, tickets voided
        B.PAID: frozenset(),
        B.VOID: frozenset(),
    }
)
EDITABLE: frozenset[BillStatus] = frozenset({B.OPEN})
LIVE_BILLS: frozenset[BillStatus] = frozenset({B.OPEN, B.HELD})  # the counter screen's default list


class ShiftStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


class CashMovementKind(StrEnum):
    """Cash put into / taken out of the drawer outside a sale (petty cash, a float top-up, a bank drop)."""

    CASH_IN = "CASH_IN"
    CASH_OUT = "CASH_OUT"
    # 9c-1 (ADR 0043): written by the COD cash flows only, never by the manual cash endpoint; each links its source
    RIDER_CASH_DEPOSIT = "RIDER_CASH_DEPOSIT"  # a rider's COD cash counted into this drawer (+ ledger DEPOSIT row)
    RIDER_CASH_REVERSAL = "RIDER_CASH_REVERSAL"  # a deposit taken back out (+ ledger REVERSAL row); subtracted
    COD_HANDOVER = "COD_HANDOVER"  # COD cash taken at the counter / by own fleet with no rider leg (+ the order)


class ManualCashKind(StrEnum):
    """What a cashier may record by hand (POST .../shifts/{id}/cash): never the linked COD kinds."""

    CASH_IN = "CASH_IN"
    CASH_OUT = "CASH_OUT"


RIDER_CASH_MOVEMENTS: frozenset[CashMovementKind] = frozenset(
    {CashMovementKind.RIDER_CASH_DEPOSIT, CashMovementKind.RIDER_CASH_REVERSAL}
)


POS_DISCOUNT_CODE = "POS-DISCOUNT"  # how a cashier's discount shows in the breakdown (never a coupons row)


class Tender(StrEnum):
    """How a counter payment is made (7c-2, D3). Values are also orders.payment_method values (PaymentMethod)."""

    CASH = "CASH"  # tendered >= amount; change given back (only on the payment that settles the bill)
    CARD = "CARD"  # an external terminal: its approval reference only (never a card number)
    UPI = "UPI"  # the payment gateway (mock): a QR / pay link, PENDING until the gateway says CAPTURED
    WALLET = "WALLET"  # the customer's wallet, after the customer's OTP


class PosPaymentStatus(StrEnum):
    PENDING = "PENDING"  # UPI only: waiting for the customer to pay
    CAPTURED = "CAPTURED"  # counts towards the bill
    FAILED = "FAILED"  # UPI declined / expired at the gateway
    CANCELLED = "CANCELLED"  # UPI cancelled at the counter before it was paid


HOLDS_AMOUNT: frozenset[PosPaymentStatus] = frozenset({PosPaymentStatus.PENDING, PosPaymentStatus.CAPTURED})
