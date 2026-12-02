"""
PURPOSE:    The supplier list (Phase 8b-1, ADR 0034; head office, shared by every outlet): suppliers and what each
            supplies (pack size, last price per pack, the item's preferred supplier). Every write is audited.
LAYER:      modules / purchasing (application)
DEPENDS ON: purchasing.models, inventory.models, audit
USED BY:    purchasing.router_admin

RULES:
  - a supplier's code is unique; a change can carry `expected_version` (409 STALE_VERSION when it moved);
  - one PREFERRED supplier per item (uq_supplier_items_preferred): naming a new one un-prefers the old one in the same
    transaction; two managers doing it at once -> one wins, the other 409;
  - an inactive supplier keeps its history but takes no new purchase orders.
PII: contact name / phone / email are business contacts; they stay out of audit snapshots and logs.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError, StaleVersionError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.inventory.models import InventoryItem
from app.modules.purchasing.errors import PurchaseOrderInvalidError
from app.modules.purchasing.models import Supplier, SupplierItem

SUPPLIER_FIELDS = ("name", "gstin", "contact_name", "phone", "email", "payment_terms_days", "is_active")


class SupplierService:
    """Supplier list use cases (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snap(self, supplier_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(Supplier, supplier_id, populate_existing=True)
        if row is None:
            return None
        return {
            "code": row.code,
            "name": row.name,
            "gstin": row.gstin,
            "terms": row.payment_terms_days,
            "active": row.is_active,
        }  # no contact details (business PII)

    async def _snap_items(self, supplier_id: uuid.UUID) -> dict[str, Any] | None:
        rows = await self.uow.session.execute(
            select(SupplierItem.item_id, SupplierItem.pack_size, SupplierItem.is_preferred).where(
                SupplierItem.supplier_id == supplier_id
            )
        )
        return {"items": sorted([str(i), p, pref] for i, p, pref in rows.tuples())}

    # ------------------------------------------------------------------ reads
    async def suppliers(self, *, active_only: bool, limit: int) -> list[Supplier]:
        stmt = select(Supplier)
        if active_only:
            stmt = stmt.where(Supplier.is_active)
        return list((await self.uow.session.scalars(stmt.order_by(Supplier.code).limit(limit))).all())

    async def supplier(self, supplier_id: uuid.UUID) -> Supplier:
        row = await self.uow.session.get(Supplier, supplier_id, populate_existing=True)
        if row is None:
            raise NotFoundError("Supplier not found")
        return row

    async def items(self, supplier_id: uuid.UUID) -> list[tuple[SupplierItem, InventoryItem]]:
        rows = await self.uow.session.execute(
            select(SupplierItem, InventoryItem)
            .join(InventoryItem, InventoryItem.id == SupplierItem.item_id)
            .where(SupplierItem.supplier_id == supplier_id)
            .order_by(InventoryItem.code)
            .execution_options(populate_existing=True)
        )
        return [(s, i) for s, i in rows.tuples()]

    # ------------------------------------------------------------------ writes
    @audit_log("purchasing.supplier.create", entity="supplier", entity_arg=None, snapshot="_snap")
    async def create(self, *, code: str, name: str, **fields: Any) -> Supplier:
        row = Supplier(code=code, name=name, created_by=self.actor.subject_id)
        for key, value in fields.items():
            if key in SUPPLIER_FIELDS:
                setattr(row, key, value)
        self.uow.session.add(row)
        try:
            async with self.uow.session.begin_nested():
                await self.uow.session.flush()
        except IntegrityError:
            raise ConflictError("A supplier with this code already exists.") from None  # uq_suppliers_code
        await self.uow.session.refresh(row)
        return row

    @audit_log("purchasing.supplier.update", entity="supplier", entity_arg="supplier_id", snapshot="_snap")
    async def update(
        self, *, supplier_id: uuid.UUID, changes: dict[str, Any], expected_version: int | None
    ) -> Supplier:
        row = await self.supplier(supplier_id)
        if expected_version is not None and row.version != expected_version:
            raise StaleVersionError(f"The supplier is at version {row.version}; reload it and retry.")
        for key, value in changes.items():
            if key in SUPPLIER_FIELDS:
                setattr(row, key, value)
        row.updated_by = self.actor.subject_id
        await self.uow.session.flush()  # ORM version CAS: a concurrent edit -> StaleDataError -> 409
        await self.uow.session.refresh(row)
        return row

    @audit_log("purchasing.supplier.item", entity="supplier", entity_arg="supplier_id", snapshot="_snap_items")
    async def set_item(
        self,
        *,
        supplier_id: uuid.UUID,
        item_id: uuid.UUID,
        pack_size: int,
        last_price_paise: int | None,
        is_preferred: bool,
    ) -> None:
        """Add or change what the supplier supplies. Preferred: the item's other suppliers stop being preferred."""
        await self.supplier(supplier_id)
        item = await self.uow.session.get(InventoryItem, item_id)
        if item is None or not item.is_active:
            raise PurchaseOrderInvalidError("Unknown or inactive ingredient.")
        session = self.uow.session
        try:
            async with session.begin_nested():
                if is_preferred:
                    await session.execute(
                        update(SupplierItem)
                        .where(
                            SupplierItem.item_id == item_id,
                            SupplierItem.supplier_id != supplier_id,
                            SupplierItem.is_preferred,
                        )
                        .values(is_preferred=False)
                    )
                link = await session.get(SupplierItem, (supplier_id, item_id), populate_existing=True)
                if link is None:
                    link = SupplierItem(supplier_id=supplier_id, item_id=item_id)
                    session.add(link)
                link.pack_size = pack_size
                link.is_preferred = is_preferred
                if last_price_paise is not None:
                    link.last_price_paise = last_price_paise
                await session.flush()
        except IntegrityError:
            # uq_supplier_items_preferred: another supplier was made preferred for the item at the same moment
            raise ConflictError("Another supplier was just made the preferred one for this item; retry.") from None

    @audit_log("purchasing.supplier.item_remove", entity="supplier", entity_arg="supplier_id", snapshot="_snap_items")
    async def remove_item(self, *, supplier_id: uuid.UUID, item_id: uuid.UUID) -> None:
        await self.supplier(supplier_id)
        result = await self.uow.session.execute(
            delete(SupplierItem).where(SupplierItem.supplier_id == supplier_id, SupplierItem.item_id == item_id)
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            raise NotFoundError("The supplier does not list this item")
