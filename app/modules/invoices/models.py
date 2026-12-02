"""
PURPOSE:    The GST tax invoice of an order (7c-2, ADR 0032): its number (gap-free per outlet per financial year), the
            seller as it was (legal name, GSTIN, FSSAI, address), the lines with HSN / SAC and their GST, the totals
            and the payments. One per order; written once, never changed (a DB trigger refuses UPDATE / DELETE).
LAYER:      modules / invoices (persistence)
DEPENDS ON: common.base.models
USED BY:    invoices (numbering, builder, service, schemas), pos.payments (counter: at full payment), invoices.consumer
            (online: at DELIVERED), pos.reports (the Z-report's first / last number)

RULES (enforced by the DATABASE):
  - one invoice per order (uq_invoices_order); one number per (outlet, financial year, seq) (uq_invoices_outlet_fy_seq)
    and every number unique (uq_invoices_number)
  - the totals add up: grand total = taxable + CGST + SGST + IGST; intra-state has no IGST, inter-state only IGST
  - append-only (trigger invoices_immutable): a correction is a credit note (refund workflow), never an edit
PII: none. A B2C invoice needs no buyer name or address (GST rules for B2C under the threshold); only the place of
     supply is kept, so account erasure never has to touch a tax record.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, UUIDPrimaryKeyMixin


class Invoice(UUIDPrimaryKeyMixin, Base):
    """A tax invoice. Built by invoices.builder (Builder + Director), numbered by invoices.numbering."""

    __tablename__ = "invoices"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    financial_year: Mapped[str] = mapped_column(String(7), nullable=False)  # "2026-27" (April - March)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # 1, 2, 3 ... per (outlet, financial year)
    number: Mapped[str] = mapped_column(String(16), nullable=False)  # "BLR1/2627/000123" (GST: at most 16)
    issued_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)  # ONLINE | POS
    supply_kind: Mapped[str] = mapped_column(String(12), nullable=False)  # INTRA_STATE | INTER_STATE
    place_of_supply_state: Mapped[str] = mapped_column(String(2), nullable=False)
    seller: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)  # name, gstin, fssai, address, state
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)  # items + fees, each with its GST
    payments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)  # method + amount
    taxable_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    cgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    sgst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    igst_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    discount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    grand_total_paise: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("seq > 0", name="seq_positive"),
        CheckConstraint("financial_year ~ '^[0-9]{4}-[0-9]{2}$'", name="fy_format"),
        CheckConstraint("channel IN ('ONLINE', 'POS')", name="channel"),
        CheckConstraint(
            "taxable_paise >= 0 AND cgst_paise >= 0 AND sgst_paise >= 0 AND igst_paise >= 0 AND discount_paise >= 0"
            " AND grand_total_paise = taxable_paise + cgst_paise + sgst_paise + igst_paise",
            name="money",
        ),
        CheckConstraint(
            "(supply_kind = 'INTRA_STATE' AND igst_paise = 0) OR (supply_kind = 'INTER_STATE' AND cgst_paise = 0"
            " AND sgst_paise = 0)",
            name="tax_heads",
        ),
        # RULE: one invoice per order (the counter and the consumer may both try: the second finds the first).
        Index("uq_invoices_order", "order_id", unique=True),
        # RULE + PERF: gap-free numbering's backstop, and its "max(seq)" probe; an outlet's invoices newest first.
        Index("uq_invoices_outlet_fy_seq", "outlet_id", "financial_year", "seq", unique=True),
        # RULE + PERF: an invoice by its printed number (support, the customer's receipt).
        Index("uq_invoices_number", "number", unique=True),
    )
