"""
PURPOSE:    POS persistence (7c, ADR 0031 / 0032): pos_shifts (a cashier's drawer session at an outlet: its opening
            float; 7c-2: its close with the counted cash and the frozen Z-report), pos_cash_movements (cash in / out
            outside a sale), pos_bills (a counter sale while it is being put together), pos_bill_lines (what is on
            it) and pos_payments (7c-2: the tenders that pay a sent bill).
LAYER:      modules / pos (persistence)
DEPENDS ON: common.base.models, static_data.pos
USED BY:    modules.pos (service, commands, pricing, router), migration 0030

RULES (enforced by the DATABASE):
  - one OPEN shift per cashier per outlet: uq_pos_shifts_open (partial UNIQUE, SPEC "one open POS shift per cashier")
  - a bill line has a positive quantity and a line number unique on its bill (PK)
  - a bill's discount is 0..10000 bps (the cap is the code's: POS_MAX_DISCOUNT_BPS)
  - a SENT bill points at its order; a VOID one has its reason (CHECK sent_has_order / void_data)
  - 7c-2: a PAID bill has its order and paid_at; a CLOSED shift has its counted cash, variance and Z-report
  - 7c-2: a payment's amount is positive; CASH has tendered >= amount and change = tendered - amount; CARD / UPI
    have their reference, WALLET its customer and ledger entry; one client key per bill (a double tap is one
    payment); at most one PENDING (UPI) payment per bill
PII: none (a walk-in may give a name to call out; no phone / address here; a wallet payment keeps the customer id).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.pos import (
    POS_FULFILMENTS,
    BillStatus,
    CashMovementKind,
    Fulfilment,
    PosPaymentStatus,
    ShiftStatus,
    Tender,
)

_SHIFT = "status IN ('" + "', '".join(ShiftStatus) + "')"
_BILL = "status IN ('" + "', '".join(BillStatus) + "')"
_FULFIL = "fulfilment IN ('" + "', '".join(sorted(POS_FULFILMENTS)) + "')"
_CASH = "kind IN ('" + "', '".join(CashMovementKind) + "')"
_TENDER = "method IN ('" + "', '".join(Tender) + "')"
_PAYMENT = "status IN ('" + "', '".join(PosPaymentStatus) + "')"


class PosShift(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A cashier's drawer session at one outlet. Closed once, with the counted cash and the frozen Z-report (7c-2)."""

    __tablename__ = "pos_shifts"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    cashier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default=ShiftStatus.OPEN)
    opening_float_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    opened_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(default=None)
    # ---- 7c-2: the close (all set together, CHECK closed_data)
    closed_by: Mapped[uuid.UUID | None] = mapped_column(default=None)  # the cashier, or a manager (pos:shift_manage)
    counted_cash_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    expected_cash_paise: Mapped[int | None] = mapped_column(Integer, default=None)
    variance_paise: Mapped[int | None] = mapped_column(Integer, default=None)  # counted - expected (+ over, - short)
    variance_reason: Mapped[str | None] = mapped_column(String(200), default=None)
    z_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)  # frozen at close, never rewritten

    __table_args__ = (
        CheckConstraint(_SHIFT, name="status"),
        CheckConstraint("opening_float_paise >= 0", name="float_not_negative"),
        CheckConstraint(
            "(status = 'CLOSED') = (closed_at IS NOT NULL AND closed_by IS NOT NULL AND counted_cash_paise IS NOT NULL"
            " AND expected_cash_paise IS NOT NULL AND variance_paise IS NOT NULL AND z_report IS NOT NULL)",
            name="closed_data",
        ),
        CheckConstraint("counted_cash_paise IS NULL OR counted_cash_paise >= 0", name="counted_not_negative"),
        CheckConstraint(
            "variance_paise IS NULL OR variance_paise = counted_cash_paise - expected_cash_paise", name="variance_math"
        ),
        # RULE + PERF: one open shift per cashier per outlet; "my open shift here" is a probe.
        Index("uq_pos_shifts_open", "outlet_id", "cashier_id", unique=True, postgresql_where=text("status = 'OPEN'")),
        # PERF: an outlet's shift history, newest first (Z-reports, 7c-2) + FK.
        Index("ix_pos_shifts_outlet", "outlet_id", text("opened_at DESC")),
    )


class PosCashMovement(UUIDPrimaryKeyMixin, Base):
    """Cash put into / taken out of the drawer during a shift (with a reason). Append-only by convention."""

    __tablename__ = "pos_cash_movements"

    shift_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pos_shifts.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)  # 9c-1: widened from 8 (catalog-only change)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    actor_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    # 9c-1: the source of a COD movement: the rider cash ledger row (deposit / reversal), the order (counter handover)
    rider_cash_entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_cash_ledger.id"), default=None)
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), default=None)

    __table_args__ = (
        CheckConstraint(_CASH, name="kind"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),  # a reversal is its own kind, never negative
        CheckConstraint(
            "(kind IN ('RIDER_CASH_DEPOSIT', 'RIDER_CASH_REVERSAL')) = (rider_cash_entry_id IS NOT NULL)",
            name="rider_cash_link",
        ),
        CheckConstraint("(kind = 'COD_HANDOVER') = (order_id IS NOT NULL)", name="cod_handover_link"),
        # PERF: a shift's movements (drawer total, Z-report) + FK.
        Index("ix_pos_cash_movements_shift", "shift_id", "created_at"),
        # RULE: one drawer movement per ledger row, one counter handover per order (a retry never counts twice).
        Index(
            "uq_pos_cash_movements_rider_cash",
            "rider_cash_entry_id",
            unique=True,
            postgresql_where=text("rider_cash_entry_id IS NOT NULL"),
        ),
        Index("uq_pos_cash_movements_order", "order_id", unique=True, postgresql_where=text("order_id IS NOT NULL")),
    )


class PosBill(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    A counter sale being put together. Changed ONLY by POS commands (pos.commands), each under the bill's row lock;
    `version` (OptimisticLockMixin) is what LIFO undo compares (a command is undone only while it is the last one).
    """

    __tablename__ = "pos_bills"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    shift_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pos_shifts.id"), nullable=False)
    opened_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default=BillStatus.OPEN)
    fulfilment: Mapped[str] = mapped_column(String(10), nullable=False, default=Fulfilment.TAKEAWAY)
    table_no: Mapped[str | None] = mapped_column(String(10), default=None)
    customer_name: Mapped[str | None] = mapped_column(String(60), default=None)  # "for Ravi" (optional, called out)
    discount_bps: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    discount_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    next_line_no: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), default=None)
    held_at: Mapped[datetime | None] = mapped_column(default=None)
    sent_at: Mapped[datetime | None] = mapped_column(default=None)
    paid_at: Mapped[datetime | None] = mapped_column(default=None)  # 7c-2
    voided_at: Mapped[datetime | None] = mapped_column(default=None)
    void_reason: Mapped[str | None] = mapped_column(String(200), default=None)

    __table_args__ = (
        CheckConstraint(_BILL, name="status"),
        CheckConstraint(_FULFIL, name="fulfilment"),
        CheckConstraint("discount_bps BETWEEN 0 AND 10000", name="discount_range"),
        CheckConstraint("(status = 'SENT') <= (order_id IS NOT NULL)", name="sent_has_order"),
        CheckConstraint(
            "(status = 'PAID') = (paid_at IS NOT NULL) AND (status <> 'PAID' OR order_id IS NOT NULL)", name="paid_data"
        ),
        CheckConstraint("(status = 'VOID') = (voided_at IS NOT NULL AND void_reason IS NOT NULL)", name="void_data"),
        CheckConstraint("fulfilment <> 'DINE_IN' OR table_no IS NOT NULL", name="dine_in_table"),
        # PERF: an outlet's live bills (open + held) for the counter screen: partial, small.
        Index(
            "ix_pos_bills_outlet_live",
            "outlet_id",
            "status",
            "created_at",
            postgresql_where=text("status IN ('HELD', 'OPEN')"),
        ),
        # PERF: a shift's bills (Z-report, 7c-2) + FK.
        Index("ix_pos_bills_shift", "shift_id"),
    )


class PosBillLine(Base):
    """One line of a bill. `line_no` never reused on a bill (next_line_no), so an undo can put a line back."""

    __tablename__ = "pos_bill_lines"

    bill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pos_bills.id", ondelete="CASCADE"), primary_key=True)
    line_no: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("product_variants.id"), nullable=False)
    qty: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (CheckConstraint("qty > 0", name="qty_positive"),)


class PosPayment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    One tender on a sent bill (7c-2, D2). CAPTURED rows add up to at most the order's grand total (checked under the
    bill's row lock: a PENDING UPI payment holds its amount too); the bill becomes PAID when they reach it exactly.
    Written only by pos.payments (one row per client key: a double tap answers the same payment).
    """

    __tablename__ = "pos_payments"

    bill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pos_bills.id"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    shift_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pos_shifts.id"), nullable=False)  # whose drawer took it
    client_key: Mapped[str] = mapped_column(String(64), nullable=False)
    method: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # what it pays of the bill
    tendered_paise: Mapped[int | None] = mapped_column(Integer, default=None)  # CASH: handed over
    change_paise: Mapped[int | None] = mapped_column(Integer, default=None)  # CASH: handed back
    reference: Mapped[str | None] = mapped_column(String(64), default=None)  # CARD approval code / UPI gateway ref
    pay_url: Mapped[str | None] = mapped_column(String(300), default=None)  # UPI: what the QR encodes
    customer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("customers.id"), default=None)  # WALLET
    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(default=None)  # WALLET: the ORDER_PAYMENT entry
    actor_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    captured_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint(_TENDER, name="method"),
        CheckConstraint(_PAYMENT, name="status"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("(status = 'CAPTURED') = (captured_at IS NOT NULL)", name="captured_data"),
        CheckConstraint("status <> 'PENDING' OR method = 'UPI'", name="only_upi_pends"),
        CheckConstraint(
            "(method = 'CASH') = (tendered_paise IS NOT NULL AND change_paise IS NOT NULL)"
            " AND (tendered_paise IS NULL OR (tendered_paise >= amount_paise"
            " AND change_paise = tendered_paise - amount_paise))",
            name="cash_math",
        ),
        CheckConstraint("method NOT IN ('CARD', 'UPI') OR reference IS NOT NULL", name="reference_present"),
        CheckConstraint(
            "(method = 'WALLET') = (customer_id IS NOT NULL AND ledger_entry_id IS NOT NULL)", name="wallet_data"
        ),
        # RULE: a double tap (same client key on the same bill) is ONE payment.
        Index("uq_pos_payments_bill_key", "bill_id", "client_key", unique=True),
        # RULE: one QR out at a time per bill (a second UPI waits for the first to be paid / cancelled).
        Index("uq_pos_payments_pending", "bill_id", unique=True, postgresql_where=text("status = 'PENDING'")),
        # PERF: a shift's tenders (drawer, X / Z report) + FK.
        Index("ix_pos_payments_shift", "shift_id", "method", "status"),
        # FK index (the order's payments: invoice).
        Index("ix_pos_payments_order", "order_id"),
    )
