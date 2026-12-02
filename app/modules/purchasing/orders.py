"""
PURPOSE:    Purchase orders (Phase 8b-1, ADR 0034): an outlet orders ingredients from one supplier, priced per pack.
            DRAFT (lines editable) -> SUBMITTED (the requester) -> APPROVED / REJECTED (ANOTHER person: four eyes) ->
            goods received (purchasing.receiving) -> RECEIVED, or CLOSED short; CANCELLED before any goods arrive.
            Every write is audited (@audit_log: the audit row and the change commit together).
LAYER:      modules / purchasing (application)
DEPENDS ON: purchasing (models, errors, static data), inventory.models, outlets.models, audit
USED BY:    purchasing.router_admin, purchasing.receiving (PoLifecycle.locked / move)

RULES:
  - who: `purchase:manage` creates, edits, submits, cancels, closes; `purchase:approve` approves / rejects (at the
    order's outlet, checked by the router);
  - four eyes: the approver / rejecter is neither the order's creator nor its submitter (403 PURCHASE_SELF_APPROVAL;
    CHECK four_eyes in the DB backs it);
  - every change names the version the caller saw (409 STALE_VERSION when it moved) and follows PO_TRANSITIONS (409
    INVALID_STATE_TRANSITION otherwise);
  - an order belongs to one outlet: another outlet's path answers 404 (no existence leak).
CONCURRENCY: every change locks the order row FOR UPDATE first (receipts then lock stock rows, item-id order), so a
             decision and a delivery, or two deliveries, serialise on it.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import delete, func, select

from app.common.static_data.purchasing import MAX_PO_LINES, PO_TRANSITIONS, PoStatus
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.inventory.models import InventoryItem
from app.modules.inventory.schemas import MAX_QTY
from app.modules.outlets.models import Outlet
from app.modules.purchasing.errors import (
    InvalidPoTransitionError,
    PurchaseOrderInvalidError,
    PurchaseSelfApprovalError,
    StalePurchaseOrderError,
)
from app.modules.purchasing.models import GoodsReceipt, PurchaseOrder, PurchaseOrderLine, Supplier


@dataclass(frozen=True, slots=True)
class LineSpec:
    """One requested line: `packs` of `pack_size` base units at `price_per_pack_paise`."""

    item_id: uuid.UUID
    packs: int
    pack_size: int
    price_per_pack_paise: int


class PoLifecycle:
    """
    PATTERN:      State machine (table-driven): PO_TRANSITIONS (static_data.purchasing) is the only list of legal
                  moves; `move()` is the only place a status changes.
    WHY:          approval, receiving, cancelling and closing are written by different people through different routes;
                  one table + one guard means no route can skip approval (DRAFT -> APPROVED) or receive into a
                  cancelled order, and the table is testable on its own (tests/unit/test_purchasing_units.py).
    HOW TO EXTEND: a new status (e.g. SENT_TO_SUPPLIER) = a PoStatus member, its row in PO_TRANSITIONS, the CHECK on
                  purchase_orders.status (a migration), and the use case that moves into it via `move()`.
    USED BY:      PurchaseOrderService (submit / approve / reject / cancel / close), ReceivingService (receive).
    """

    def __init__(self, session: Any) -> None:
        self.session = session

    async def locked(self, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int | None) -> PurchaseOrder:
        """The order FOR UPDATE (the first lock of every change); 404 for another outlet's; 409 on a stale version."""
        po: PurchaseOrder | None = await self.session.scalar(
            select(PurchaseOrder)
            .where(PurchaseOrder.id == po_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if po is None or po.outlet_id != outlet_id:
            raise NotFoundError("Purchase order not found")
        if version is not None and po.version != version:
            raise StalePurchaseOrderError(f"The purchase order is at version {po.version}; reload it and retry.")
        return po

    @staticmethod
    def move(po: PurchaseOrder, to: PoStatus) -> None:
        current = PoStatus(po.status)
        if to not in PO_TRANSITIONS[current]:
            raise InvalidPoTransitionError(f"A {current} purchase order cannot become {to}.")
        po.status = to.value


class PurchaseOrderService:
    """Purchase order use cases (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor
        self.lifecycle = PoLifecycle(uow.session)

    async def _snap(self, po_id: uuid.UUID) -> dict[str, Any] | None:
        po = await self.uow.session.get(PurchaseOrder, po_id, populate_existing=True)
        if po is None:
            return None
        lines = await self.uow.session.execute(
            select(PurchaseOrderLine.item_id, PurchaseOrderLine.packs_ordered, PurchaseOrderLine.packs_received).where(
                PurchaseOrderLine.purchase_order_id == po_id
            )
        )
        return {
            "status": po.status,
            "supplier_id": str(po.supplier_id),
            "total_paise": po.total_paise,
            "received_paise": po.received_paise,
            "decided_by": po.decided_by,
            "lines": sorted([str(i), o, r] for i, o, r in lines.tuples()),
        }

    # ------------------------------------------------------------------ reads
    async def _outlet(self, outlet_id: uuid.UUID) -> None:
        outlet = await self.uow.session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")

    async def orders(
        self, outlet_id: uuid.UUID, *, status: PoStatus | None, before: uuid.UUID | None, limit: int
    ) -> list[tuple[PurchaseOrder, Supplier]]:
        """Newest first, keyset on id (UUIDv7). PERF: ix_purchase_orders_outlet."""
        stmt = (
            select(PurchaseOrder, Supplier)
            .join(Supplier, Supplier.id == PurchaseOrder.supplier_id)
            .where(PurchaseOrder.outlet_id == outlet_id)
        )
        if status is not None:
            stmt = stmt.where(PurchaseOrder.status == status.value)
        if before is not None:
            stmt = stmt.where(PurchaseOrder.id < before)
        rows = await self.uow.session.execute(stmt.order_by(PurchaseOrder.id.desc()).limit(limit))
        return [(p, s) for p, s in rows.tuples()]

    async def order(
        self, outlet_id: uuid.UUID, po_id: uuid.UUID
    ) -> tuple[PurchaseOrder, Supplier, list[tuple[PurchaseOrderLine, InventoryItem]]]:
        row = (
            await self.uow.session.execute(
                select(PurchaseOrder, Supplier)
                .join(Supplier, Supplier.id == PurchaseOrder.supplier_id)
                .where(PurchaseOrder.id == po_id)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None or row[0].outlet_id != outlet_id:
            raise NotFoundError("Purchase order not found")
        lines = await self.uow.session.execute(  # PERF: uq_purchase_order_lines_po_item (order prefix)
            select(PurchaseOrderLine, InventoryItem)
            .join(InventoryItem, InventoryItem.id == PurchaseOrderLine.item_id)
            .where(PurchaseOrderLine.purchase_order_id == po_id)
            .order_by(InventoryItem.code)
            .execution_options(populate_existing=True)
        )
        return row[0], row[1], [(ln, i) for ln, i in lines.tuples()]

    async def receipts(self, outlet_id: uuid.UUID, po_id: uuid.UUID) -> list[GoodsReceipt]:
        po = await self.uow.session.get(PurchaseOrder, po_id)
        if po is None or po.outlet_id != outlet_id:
            raise NotFoundError("Purchase order not found")
        rows = await self.uow.session.scalars(  # PERF: uq_goods_receipts_po_key (order prefix)
            select(GoodsReceipt).where(GoodsReceipt.purchase_order_id == po_id).order_by(GoodsReceipt.id)
        )
        return list(rows.all())

    # ------------------------------------------------------------------ draft
    async def _active_supplier(self, supplier_id: uuid.UUID) -> Supplier:
        supplier = await self.uow.session.get(Supplier, supplier_id)
        if supplier is None or not supplier.is_active:
            raise PurchaseOrderInvalidError("Unknown or inactive supplier.")
        return supplier

    async def _check_lines(self, lines: Sequence[LineSpec]) -> None:
        if not lines or len(lines) > MAX_PO_LINES:
            raise PurchaseOrderInvalidError(f"A purchase order has 1 to {MAX_PO_LINES} lines.")
        ids = [ln.item_id for ln in lines]
        if len(set(ids)) != len(ids):
            raise PurchaseOrderInvalidError("An ingredient appears twice; give it once with the total packs.")
        if any(ln.packs * ln.pack_size > MAX_QTY for ln in lines):
            raise PurchaseOrderInvalidError(f"A line is at most {MAX_QTY} base units (packs x pack size).")
        active = set(
            (
                await self.uow.session.scalars(
                    select(InventoryItem.id).where(InventoryItem.id.in_(ids), InventoryItem.is_active)
                )
            ).all()
        )
        if active != set(ids):
            raise PurchaseOrderInvalidError("Unknown or inactive ingredient on the order.")

    async def _write_lines(self, po: PurchaseOrder, lines: Sequence[LineSpec]) -> None:
        await self.uow.session.execute(delete(PurchaseOrderLine).where(PurchaseOrderLine.purchase_order_id == po.id))
        self.uow.session.add_all(
            [
                PurchaseOrderLine(
                    purchase_order_id=po.id,
                    item_id=ln.item_id,
                    packs_ordered=ln.packs,
                    pack_size=ln.pack_size,
                    price_per_pack_paise=ln.price_per_pack_paise,
                )
                for ln in lines
            ]
        )
        po.total_paise = sum(ln.packs * ln.price_per_pack_paise for ln in lines)

    @audit_log("purchasing.po.create", entity="purchase_order", entity_arg=None, snapshot="_snap")
    async def create(
        self,
        *,
        outlet_id: uuid.UUID,
        supplier_id: uuid.UUID,
        lines: Sequence[LineSpec],
        expected_on: date | None,
        note: str | None,
    ) -> PurchaseOrder:
        await self._outlet(outlet_id)
        await self._active_supplier(supplier_id)
        await self._check_lines(lines)
        po = PurchaseOrder(
            outlet_id=outlet_id,
            supplier_id=supplier_id,
            status=PoStatus.DRAFT.value,
            expected_on=expected_on,
            note=note,
            total_paise=0,
            received_paise=0,
            created_by=self.actor.subject_id,
        )
        self.uow.session.add(po)
        await self.uow.session.flush()
        await self._write_lines(po, lines)
        await self.uow.session.flush()
        await self.uow.session.refresh(po)
        return po

    @audit_log("purchasing.po.update", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def update(
        self,
        *,
        outlet_id: uuid.UUID,
        po_id: uuid.UUID,
        version: int,
        changes: dict[str, Any],
        lines: Sequence[LineSpec] | None,
    ) -> PurchaseOrder:
        """A DRAFT only: its note, expected date and (all of) its lines."""
        po = await self.lifecycle.locked(outlet_id, po_id, version)  # LOCK: the order
        if po.status != PoStatus.DRAFT:
            raise InvalidPoTransitionError(f"A {po.status} purchase order can no longer be edited.")
        for key in ("note", "expected_on"):
            if key in changes:
                setattr(po, key, changes[key])
        if lines is not None:
            await self._check_lines(lines)
            await self._write_lines(po, lines)
        po.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        await self.uow.session.refresh(po)
        return po

    # ------------------------------------------------------------------ the lifecycle
    @audit_log("purchasing.po.submit", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def submit(self, *, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int) -> PurchaseOrder:
        po = await self.lifecycle.locked(outlet_id, po_id, version)  # LOCK: the order
        self.lifecycle.move(po, PoStatus.SUBMITTED)
        await self._active_supplier(po.supplier_id)  # it may have been deactivated since the draft
        items = (
            await self.uow.session.scalars(
                select(PurchaseOrderLine.item_id).where(PurchaseOrderLine.purchase_order_id == po.id)
            )
        ).all()
        inactive = await self.uow.session.scalar(
            select(func.count()).select_from(InventoryItem).where(InventoryItem.id.in_(items), ~InventoryItem.is_active)
        )
        if not items or inactive:
            raise PurchaseOrderInvalidError("The order has no lines or an ingredient that is no longer active.")
        po.requested_by = self.actor.subject_id
        po.submitted_at = func.now()
        po.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        await self.uow.session.refresh(po)
        return po

    async def _decide(
        self, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, to: PoStatus, note: str | None
    ) -> PurchaseOrder:
        po = await self.lifecycle.locked(outlet_id, po_id, version)  # LOCK: the order
        self.lifecycle.move(po, to)
        if self.actor.subject_id in (po.requested_by, po.created_by):
            raise PurchaseSelfApprovalError()  # four eyes (the DB CHECK would refuse it too)
        po.decided_by = self.actor.subject_id
        po.decided_at = func.now()
        po.decision_note = note
        po.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        await self.uow.session.refresh(po)
        return po

    @audit_log("purchasing.po.approve", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def approve(self, *, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, note: str | None) -> PurchaseOrder:
        return await self._decide(outlet_id, po_id, version, PoStatus.APPROVED, note)

    @audit_log("purchasing.po.reject", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def reject(self, *, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, note: str) -> PurchaseOrder:
        return await self._decide(outlet_id, po_id, version, PoStatus.REJECTED, note)

    async def _end(
        self, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, to: PoStatus, reason: str
    ) -> PurchaseOrder:
        po = await self.lifecycle.locked(outlet_id, po_id, version)  # LOCK: the order
        self.lifecycle.move(po, to)
        po.closed_reason = reason
        po.updated_by = self.actor.subject_id
        await self.uow.session.flush()
        await self.uow.session.refresh(po)
        return po

    @audit_log("purchasing.po.cancel", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def cancel(self, *, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, reason: str) -> PurchaseOrder:
        """Before any goods arrived (DRAFT / SUBMITTED / APPROVED); afterwards a short order is CLOSED instead."""
        return await self._end(outlet_id, po_id, version, PoStatus.CANCELLED, reason)

    @audit_log("purchasing.po.close", entity="purchase_order", entity_arg="po_id", snapshot="_snap")
    async def close(self, *, outlet_id: uuid.UUID, po_id: uuid.UUID, version: int, reason: str) -> PurchaseOrder:
        """A part-delivered order accepted as final: nothing more is expected (it leaves "on order")."""
        return await self._end(outlet_id, po_id, version, PoStatus.CLOSED, reason)
