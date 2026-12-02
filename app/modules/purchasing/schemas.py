"""
PURPOSE:    Request / response models of the purchasing admin API (Phase 8b-1): suppliers and their items, purchase
            orders (per pack), goods receipts, reorder suggestions.
LAYER:      modules / purchasing (HTTP schemas)
DEPENDS ON: pydantic, purchasing (models, suggestions), inventory.models, static_data.purchasing
USED BY:    purchasing.router_admin
PII: supplier contacts are returned to staff only (admin API); never logged.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.common.static_data.inventory import TargetSource
from app.common.static_data.purchasing import (
    MAX_PACK_PRICE_PAISE,
    MAX_PACK_SIZE,
    MAX_PACKS,
    MAX_PO_LINES,
)
from app.modules.inventory.models import InventoryItem
from app.modules.purchasing.models import (
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
    SupplierItem,
)
from app.modules.purchasing.suggestions import Suggestion

Code = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{1,31}$")
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
Gstin = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[0-9]{2}[A-Za-z0-9]{13}$")]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+?[0-9][0-9 -]{5,18}$")]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]
BatchCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


def po_number(number: int) -> str:
    return f"PO-{number:06d}"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ================================================================ suppliers
class SupplierIn(_In):
    code: Code = Field(examples=["FRESHFARM"])
    name: Name = Field(examples=["Fresh Farm Poultry"])
    gstin: Gstin | None = Field(default=None, examples=["29ABCDE1234F1Z5"])
    contact_name: Name | None = None
    phone: Phone | None = Field(default=None, examples=["+91 98450 00000"])
    email: Email | None = None
    payment_terms_days: int = Field(default=0, ge=0, le=180, description="Days of credit the supplier gives")


class SupplierPatchIn(_In):
    name: Name | None = None
    gstin: Gstin | None = None
    contact_name: Name | None = None
    phone: Phone | None = None
    email: Email | None = None
    payment_terms_days: int | None = Field(default=None, ge=0, le=180)
    is_active: bool | None = None
    expected_version: int | None = Field(default=None, description="The version you saw (409 if it changed)")


class SupplierOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    gstin: str | None
    contact_name: str | None
    phone: str | None
    email: str | None
    payment_terms_days: int
    is_active: bool
    version: int

    @classmethod
    def of(cls, row: Supplier) -> SupplierOut:
        return cls.model_validate(row, from_attributes=True)


class SupplierItemIn(_In):
    pack_size: int = Field(gt=0, le=MAX_PACK_SIZE, examples=[5000], description="Base units in one pack (5 kg = 5000)")
    last_price_paise: int | None = Field(default=None, ge=0, le=MAX_PACK_PRICE_PAISE, description="Per pack")
    is_preferred: bool = Field(default=False, description="This item's usual supplier (one per item)")


class SupplierItemOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    pack_size: int
    last_price_paise: int | None
    is_preferred: bool

    @classmethod
    def of(cls, link: SupplierItem, item: InventoryItem) -> SupplierItemOut:
        return cls(
            item_id=item.id,
            code=item.code,
            name=item.name,
            unit=item.unit,
            pack_size=link.pack_size,
            last_price_paise=link.last_price_paise,
            is_preferred=link.is_preferred,
        )


class SupplierDetailOut(SupplierOut):
    items: list[SupplierItemOut]


# ================================================================ purchase orders
class PoLineIn(_In):
    item_id: uuid.UUID
    packs: int = Field(gt=0, le=MAX_PACKS, examples=[4])
    pack_size: int = Field(gt=0, le=MAX_PACK_SIZE, examples=[5000], description="Base units per pack")
    price_per_pack_paise: int = Field(ge=0, le=MAX_PACK_PRICE_PAISE, examples=[112500], description="Per PACK")


class PoIn(_In):
    supplier_id: uuid.UUID
    lines: list[PoLineIn] = Field(min_length=1, max_length=MAX_PO_LINES)
    expected_on: date | None = Field(default=None, description="When the supplier should deliver")
    note: Note | None = None


class PoPatchIn(_In):
    version: int = Field(description="The version you saw (409 STALE_VERSION if it changed)")
    lines: list[PoLineIn] | None = Field(default=None, min_length=1, max_length=MAX_PO_LINES, description="All lines")
    expected_on: date | None = None
    note: Note | None = None


class VersionIn(_In):
    version: int = Field(description="The version you saw (409 STALE_VERSION if it changed)")


class ApproveIn(VersionIn):
    note: Note | None = None


class RejectIn(VersionIn):
    note: Note = Field(description="Why (shown to the requester)")


class EndIn(VersionIn):
    reason: Reason = Field(examples=["Supplier cannot deliver the rest this week"])


class SupplierRef(BaseModel):
    id: uuid.UUID
    code: str
    name: str


class PoOut(BaseModel):
    id: uuid.UUID
    number: str = Field(examples=["PO-000123"])
    outlet_id: uuid.UUID
    supplier: SupplierRef
    status: str = Field(examples=["APPROVED"])
    expected_on: date | None
    note: str | None
    total_paise: int = Field(description="Ordered: sum of packs x price per pack")
    received_paise: int = Field(description="Received so far, at the prices actually charged")
    created_by: uuid.UUID | None
    requested_by: uuid.UUID | None = Field(description="Who submitted it")
    submitted_at: datetime | None
    decided_by: uuid.UUID | None = Field(description="Who approved / rejected it (never the requester)")
    decided_at: datetime | None
    decision_note: str | None
    closed_reason: str | None
    created_at: datetime
    version: int

    @classmethod
    def of(cls, po: PurchaseOrder, supplier: Supplier) -> PoOut:
        return cls(
            id=po.id,
            number=po_number(po.number),
            outlet_id=po.outlet_id,
            supplier=SupplierRef(id=supplier.id, code=supplier.code, name=supplier.name),
            status=po.status,
            expected_on=po.expected_on,
            note=po.note,
            total_paise=po.total_paise,
            received_paise=po.received_paise,
            created_by=po.created_by,
            requested_by=po.requested_by,
            submitted_at=po.submitted_at,
            decided_by=po.decided_by,
            decided_at=po.decided_at,
            decision_note=po.decision_note,
            closed_reason=po.closed_reason,
            created_at=po.created_at,
            version=po.version,
        )


class PoLineOut(BaseModel):
    id: uuid.UUID
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    packs_ordered: int
    packs_received: int
    packs_outstanding: int
    pack_size: int
    qty_ordered: int = Field(description="Base units: packs x pack size")
    qty_received: int
    price_per_pack_paise: int
    line_total_paise: int

    @classmethod
    def of(cls, line: PurchaseOrderLine, item: InventoryItem) -> PoLineOut:
        return cls(
            id=line.id,
            item_id=item.id,
            code=item.code,
            name=item.name,
            unit=item.unit,
            packs_ordered=line.packs_ordered,
            packs_received=line.packs_received,
            packs_outstanding=line.packs_ordered - line.packs_received,
            pack_size=line.pack_size,
            qty_ordered=line.packs_ordered * line.pack_size,
            qty_received=line.packs_received * line.pack_size,
            price_per_pack_paise=line.price_per_pack_paise,
            line_total_paise=line.packs_ordered * line.price_per_pack_paise,
        )


class PoDetailOut(PoOut):
    lines: list[PoLineOut]


# ================================================================ goods receipts
class ReceiptLineIn(_In):
    po_line_id: uuid.UUID = Field(description="The purchase order line delivered against")
    packs: int = Field(gt=0, le=MAX_PACKS, examples=[2])
    price_per_pack_paise: int | None = Field(
        default=None, ge=0, le=MAX_PACK_PRICE_PAISE, description="Actually charged (default: the order's price)"
    )
    expires_on: date | None = Field(default=None, description="Use-by date: required for FEFO ingredients")
    supplier_batch_code: BatchCode | None = None


class ReceiptIn(_In):
    lines: list[ReceiptLineIn] = Field(min_length=1, max_length=MAX_PO_LINES)
    supplier_invoice_no: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)] | None
    ) = None
    note: Note | None = None


class ReceiptLineOut(BaseModel):
    po_line_id: uuid.UUID
    item_id: uuid.UUID
    batch_id: uuid.UUID = Field(description="The new batch this line became")
    packs: int
    pack_size: int
    qty: int = Field(description="Base units added to stock")
    price_per_pack_paise: int
    ordered_price_paise: int
    price_variance_paise: int = Field(description="(charged - ordered) x packs: + = dearer than ordered")
    cost_paise: int
    expires_on: date | None
    supplier_batch_code: str | None

    @classmethod
    def of(cls, ln: GoodsReceiptLine) -> ReceiptLineOut:
        return cls(
            po_line_id=ln.purchase_order_line_id,
            item_id=ln.item_id,
            batch_id=ln.batch_id,
            packs=ln.packs,
            pack_size=ln.pack_size,
            qty=ln.qty,
            price_per_pack_paise=ln.price_per_pack_paise,
            ordered_price_paise=ln.ordered_price_paise,
            price_variance_paise=(ln.price_per_pack_paise - ln.ordered_price_paise) * ln.packs,
            cost_paise=ln.cost_paise,
            expires_on=ln.expires_on,
            supplier_batch_code=ln.supplier_batch_code,
        )


class ReceiptOut(BaseModel):
    id: uuid.UUID
    purchase_order_id: uuid.UUID
    supplier_invoice_no: str | None
    note: str | None
    total_paise: int
    received_by: uuid.UUID
    created_at: datetime
    replayed: bool = Field(default=False, description="true: the same Idempotency-Key was seen; nothing was added")
    lines: list[ReceiptLineOut] = Field(default_factory=list)

    @classmethod
    def of(cls, r: GoodsReceipt, lines: Sequence[GoodsReceiptLine] = (), *, replayed: bool = False) -> ReceiptOut:
        return cls(
            id=r.id,
            purchase_order_id=r.purchase_order_id,
            supplier_invoice_no=r.supplier_invoice_no,
            note=r.note,
            total_paise=r.total_paise,
            received_by=r.received_by,
            created_at=r.created_at,
            replayed=replayed,
            lines=[ReceiptLineOut.of(ln) for ln in lines],
        )


# ================================================================ suggestions
class SuggestionOut(BaseModel):
    item_id: uuid.UUID
    code: str
    name: str
    unit: str
    available: int = Field(description="USABLE available: on hand - expired - held by open orders (8c-2)")
    expired_qty: int = Field(description="On hand but past its use-by date: not counted as available (8c-2)")
    reorder_level: int
    par_level: int | None = Field(description="The outlet's par level for the item; null = not set")
    target: int = Field(description="What the reorder tops up to: the par level, else 2 x the reorder level")
    target_source: TargetSource = Field(description="PAR (the par level) or HEURISTIC (2 x reorder level, no par)")
    on_order: int = Field(description="Base units still outstanding on submitted / approved / part-received orders")
    need: int = Field(description="target - available - on order (> 0: covered items are not listed)")
    supplier: SupplierRef | None = Field(description="The item's preferred (active) supplier, if any")
    pack_size: int | None
    packs: int | None = Field(description="Packs to order (rounded up); null without a preferred supplier")
    last_price_paise: int | None = Field(description="Per pack, from the last goods receipt or the supplier list")

    @classmethod
    def of(cls, s: Suggestion) -> SuggestionOut:
        supplier = (
            SupplierRef(id=s.supplier_id, code=s.supplier_code or "", name=s.supplier_name or "")
            if s.supplier_id is not None
            else None
        )
        return cls(
            item_id=s.item.id,
            code=s.item.code,
            name=s.item.name,
            unit=s.item.unit,
            available=s.available,
            expired_qty=s.expired,
            reorder_level=s.stock.reorder_level,
            par_level=s.stock.par_level,
            target=s.target,
            target_source=s.target_source,
            on_order=s.on_order,
            need=s.need,
            supplier=supplier,
            pack_size=s.pack_size,
            packs=s.packs,
            last_price_paise=s.last_price_paise,
        )
