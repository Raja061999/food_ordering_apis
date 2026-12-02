"""
PURPOSE:    Purchasing persistence (Phase 8b-1, ADR 0034):
            - suppliers: the head-office supplier list; supplier_items: what each supplies (pack size, last price,
              the item's preferred supplier);
            - purchase_orders + purchase_order_lines: one outlet x one supplier, requested then approved (four eyes),
              priced per PACK;
            - goods_receipts + goods_receipt_lines: deliveries against an approved order; each line is one new costed
              batch (inventory_batches) and one GRN ledger row. Append-only (trigger).
LAYER:      modules / purchasing (persistence)
DEPENDS ON: common.base.models, static_data.purchasing, inventory.models (FKs by table name)
USED BY:    modules.purchasing (suppliers, orders, receiving, suggestions, router), migration 0035

RULES (enforced by the DATABASE):
  - four eyes: the decider is never the requester nor the creator (CHECK four_eyes)
  - a submitted order has a requester; a decided one a decider (CHECKs)
  - 0 <= packs_received <= packs_ordered per line (CHECK received_bounds): never over-received
  - a receipt line's qty = packs x pack_size and cost = packs x price (CHECKs): the batch is costed exactly
  - one receipt per (order, Idempotency-Key) (uq_goods_receipts_po_key): a retried delivery is counted once
  - one preferred supplier per item (uq_supplier_items_preferred)
  - goods receipts are append-only for every role (trigger goods_receipts_append_only)
PII: supplier contact name / phone / email are business contacts; still never logged.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.purchasing import PoStatus

_STATUS = "status IN ('" + "', '".join(PoStatus) + "')"
_DECIDED = "', '".join(s for s in PoStatus if s not in (PoStatus.DRAFT, PoStatus.SUBMITTED, PoStatus.CANCELLED))
PO_NUMBER_SEQUENCE = "purchase_order_number_seq"


class Supplier(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """A supplier (head office, shared by every outlet)."""

    __tablename__ = "suppliers"

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    gstin: Mapped[str | None] = mapped_column(String(15), default=None)
    contact_name: Mapped[str | None] = mapped_column(String(120), default=None)
    phone: Mapped[str | None] = mapped_column(String(20), default=None)
    email: Mapped[str | None] = mapped_column(String(254), default=None)
    payment_terms_days: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z0-9][A-Z0-9_-]{1,31}$'", name="code_format"),
        CheckConstraint("gstin IS NULL OR gstin ~ '^[0-9]{2}[A-Z0-9]{13}$'", name="gstin_format"),
        CheckConstraint("payment_terms_days BETWEEN 0 AND 180", name="payment_terms"),
        # RULE + PERF: a supplier by its code.
        Index("uq_suppliers_code", "code", unique=True),
    )


class SupplierItem(Base):
    """What one supplier supplies: its pack, the last price paid per pack, whether it is the item's usual source."""

    __tablename__ = "supplier_items"

    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), primary_key=True)
    pack_size: Mapped[int] = mapped_column(Integer, nullable=False)  # base units (g / ml / pcs) in one pack
    last_price_paise: Mapped[int | None] = mapped_column(Integer, default=None)  # per pack; updated by every GRN
    is_preferred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"), onupdate=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("pack_size > 0", name="pack_size_positive"),
        CheckConstraint("last_price_paise IS NULL OR last_price_paise >= 0", name="price_not_negative"),
        # RULE + PERF: one preferred supplier per item (the reorder suggestion's source); partial: small.
        Index("uq_supplier_items_preferred", "item_id", unique=True, postgresql_where=text("is_preferred")),
        # FK index (an item's suppliers).
        Index("ix_supplier_items_item", "item_id"),
    )


class PurchaseOrder(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """
    One outlet's order to one supplier. DRAFT (editable) -> SUBMITTED (requester) -> APPROVED / REJECTED (another
    person) -> goods received (PARTIALLY_RECEIVED / RECEIVED) or CLOSED short; CANCELLED before any goods arrive.
    Every change locks this row FOR UPDATE first, then (receipts) the stock rows in item-id order.
    """

    __tablename__ = "purchase_orders"

    number: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text(f"nextval('{PO_NUMBER_SEQUENCE}')")
    )  # PO-000123 (gaps allowed: not a tax document)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=PoStatus.DRAFT)
    expected_on: Mapped[date | None] = mapped_column(Date, default=None)
    note: Mapped[str | None] = mapped_column(String(500), default=None)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)  # sum of packs x price ordered
    received_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)  # sum of the receipts' cost
    requested_by: Mapped[uuid.UUID | None] = mapped_column(default=None)  # who submitted it
    submitted_at: Mapped[datetime | None] = mapped_column(default=None)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(default=None)  # who approved / rejected it
    decided_at: Mapped[datetime | None] = mapped_column(default=None)
    decision_note: Mapped[str | None] = mapped_column(String(500), default=None)
    closed_reason: Mapped[str | None] = mapped_column(String(200), default=None)  # CANCELLED / CLOSED

    __table_args__ = (
        CheckConstraint(_STATUS, name="status"),
        CheckConstraint("total_paise >= 0 AND received_paise >= 0", name="money_not_negative"),
        CheckConstraint(
            "decided_by IS NULL OR (decided_by <> requested_by AND decided_by IS DISTINCT FROM created_by)",
            name="four_eyes",
        ),
        CheckConstraint("status IN ('DRAFT', 'CANCELLED') OR requested_by IS NOT NULL", name="submitted_has_requester"),
        CheckConstraint(f"status NOT IN ('{_DECIDED}') OR decided_by IS NOT NULL", name="decided_has_decider"),
        # RULE + PERF: a PO by its number.
        Index("uq_purchase_orders_number", "number", unique=True),
        # PERF: an outlet's orders, newest first (keyset on id: UUIDv7 = creation order).
        Index("ix_purchase_orders_outlet", "outlet_id", text("id DESC")),
        # PERF: what is still on order at an outlet (reorder suggestions); partial: open orders only.
        Index(
            "ix_purchase_orders_on_order",
            "outlet_id",
            postgresql_where=text("status IN ('SUBMITTED', 'APPROVED', 'PARTIALLY_RECEIVED')"),
        ),
        # FK index (a supplier's orders).
        Index("ix_purchase_orders_supplier", "supplier_id"),
    )


class PurchaseOrderLine(UUIDPrimaryKeyMixin, Base):
    """One ingredient on an order, in packs; written only under the order's row lock."""

    __tablename__ = "purchase_order_lines"

    purchase_order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purchase_orders.id", ondelete="CASCADE"), nullable=False
    )
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    packs_ordered: Mapped[int] = mapped_column(Integer, nullable=False)
    pack_size: Mapped[int] = mapped_column(Integer, nullable=False)  # base units per pack
    price_per_pack_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    packs_received: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        CheckConstraint("packs_ordered > 0 AND pack_size > 0 AND price_per_pack_paise >= 0", name="line_positive"),
        CheckConstraint("packs_received BETWEEN 0 AND packs_ordered", name="received_bounds"),
        # RULE + PERF: one line per item on an order (the order's lines by order: the unique prefix).
        Index("uq_purchase_order_lines_po_item", "purchase_order_id", "item_id", unique=True),
        # FK index (an item's order lines: on-order quantity).
        Index("ix_purchase_order_lines_item", "item_id"),
    )


class GoodsReceipt(UUIDPrimaryKeyMixin, Base):
    """One delivery against an order (append-only). The Idempotency-Key makes a retried submit count once."""

    __tablename__ = "goods_receipts"

    purchase_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_orders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 of the canonical request body
    supplier_invoice_no: Mapped[str | None] = mapped_column(String(40), default=None)
    note: Mapped[str | None] = mapped_column(String(500), default=None)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)  # sum of the lines' cost
    received_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("total_paise >= 0", name="total_not_negative"),
        # RULE + PERF: one receipt per (order, key); also an order's receipts (the unique prefix).
        Index("uq_goods_receipts_po_key", "purchase_order_id", "idempotency_key", unique=True),
    )


class GoodsReceiptLine(UUIDPrimaryKeyMixin, Base):
    """One received line = one new batch (its cost, expiry and supplier batch code) + one GRN ledger row."""

    __tablename__ = "goods_receipt_lines"

    receipt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("goods_receipts.id"), nullable=False)
    purchase_order_line_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_order_lines.id"), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_items.id"), nullable=False)
    packs: Mapped[int] = mapped_column(Integer, nullable=False)
    pack_size: Mapped[int] = mapped_column(Integer, nullable=False)
    price_per_pack_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # actual (may differ from the PO)
    ordered_price_paise: Mapped[int] = mapped_column(Integer, nullable=False)  # the PO's, for the price variance
    qty: Mapped[int] = mapped_column(Integer, nullable=False)  # base units = packs x pack_size
    cost_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)  # = packs x price_per_pack_paise
    expires_on: Mapped[date | None] = mapped_column(Date, default=None)
    supplier_batch_code: Mapped[str | None] = mapped_column(String(40), default=None)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("inventory_batches.id"), nullable=False)

    __table_args__ = (
        CheckConstraint("packs > 0 AND pack_size > 0 AND price_per_pack_paise >= 0", name="line_positive"),
        CheckConstraint("qty = packs::bigint * pack_size", name="qty_matches_packs"),
        CheckConstraint("cost_paise = packs::bigint * price_per_pack_paise", name="cost_matches_price"),
        # PERF: a receipt's lines (FK).
        Index("ix_goods_receipt_lines_receipt", "receipt_id"),
        # FK index (a PO line's deliveries).
        Index("ix_goods_receipt_lines_po_line", "purchase_order_line_id"),
        # RULE + FK: one batch per receipt line (the batch's provenance).
        Index("uq_goods_receipt_lines_batch", "batch_id", unique=True),
    )
