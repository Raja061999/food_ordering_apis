"""
PURPOSE:    Reorder suggestions (Phase 8b-1, ADR 0034, D7; par level 8c-2, ADR 0037): the items an outlet is low on
            (USABLE available below the reorder level), with what is already on order, the item's preferred
            supplier, its pack and last price, and how many packs would top it back up to its target. A READ computed
            on demand (always current), not a consumer of StockLow.
            THE single source of truth: the route AND the morning low-stock digest (purchasing.digest) call
            `suggestions()`; a parity test holds them together.
LAYER:      modules / purchasing (application + pure rule)
DEPENDS ON: inventory.models, inventory.expiry, purchasing.models, static_data.purchasing / inventory
USED BY:    purchasing.router_admin, purchasing.digest

RULE: target = the par level (target_source PAR) or, with none set, SUGGESTION_TARGET_FACTOR x the reorder level
      (HEURISTIC, 8b-1); usable available = on_hand - expired - reserved (expired stock is not cooked, held stock
      is already sold); need = target - usable available - on order; packs = ceil(need / pack size).
      Listed only when usable available < reorder level AND need > 0: what is on order already covering the target
      is not suggested again (two suggestions in a row never double-order). On order = packs still outstanding on
      the outlet's SUBMITTED / APPROVED / PARTIALLY_RECEIVED orders (submitted: probably coming).
PERF: ONE statement whatever the number of items (the on-order totals are one grouped subquery; partial index
      ix_purchase_orders_on_order; the expired part a correlated subquery on ix_inventory_batches_open), pinned in
      tests/integration/test_purchasing_queries.py.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.inventory import TargetSource
from app.common.static_data.purchasing import ON_ORDER_PO_STATUSES, SUGGESTION_TARGET_FACTOR
from app.modules.inventory.expiry import expired_qty
from app.modules.inventory.models import InventoryItem, InventoryStock
from app.modules.purchasing.models import PurchaseOrder, PurchaseOrderLine, Supplier, SupplierItem


def target_of(reorder_level: int, par_level: int | None) -> tuple[int, TargetSource]:
    """What a reorder tops up to, and where that came from. Pure."""
    if par_level is not None:
        return par_level, TargetSource.PAR
    return SUGGESTION_TARGET_FACTOR * reorder_level, TargetSource.HEURISTIC


def suggest(
    available: int, reorder_level: int, on_order: int, pack_size: int | None, par_level: int | None = None
) -> tuple[int, int | None]:
    """(base units still needed, packs to order: None without a supplier pack). Pure; never negative."""
    target, _ = target_of(reorder_level, par_level)
    need = max(0, target - available - on_order)
    if pack_size is None:
        return need, None
    return need, -(-need // pack_size)  # ceil without floats


@dataclass(frozen=True, slots=True)
class Suggestion:
    item: InventoryItem
    stock: InventoryStock
    on_order: int
    expired: int  # on hand but past its use-by date (not counted as available)
    target: int
    target_source: TargetSource
    need: int
    packs: int | None
    supplier_id: uuid.UUID | None
    supplier_code: str | None
    supplier_name: str | None
    pack_size: int | None
    last_price_paise: int | None

    @property
    def available(self) -> int:
        """Usable available: on hand - expired - held."""
        return self.stock.on_hand - self.expired - self.stock.reserved


async def suggestions(session: AsyncSession, outlet_id: uuid.UUID, *, limit: int | None) -> list[Suggestion]:
    """Every item to reorder at the outlet (by code; `limit` None = all of them: the digest counts the full set)."""
    on_order = (
        select(
            PurchaseOrderLine.item_id.label("item_id"),
            func.sum(
                (PurchaseOrderLine.packs_ordered - PurchaseOrderLine.packs_received) * PurchaseOrderLine.pack_size
            ).label("qty"),
        )
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.purchase_order_id)
        .where(
            PurchaseOrder.outlet_id == outlet_id,
            PurchaseOrder.status.in_([s.value for s in ON_ORDER_PO_STATUSES]),
        )
        .group_by(PurchaseOrderLine.item_id)
        .subquery()
    )
    expired = expired_qty()
    ordered = func.coalesce(on_order.c.qty, 0)
    target = func.coalesce(InventoryStock.par_level, SUGGESTION_TARGET_FACTOR * InventoryStock.reorder_level)
    usable = InventoryStock.on_hand - expired - InventoryStock.reserved
    stmt = (
        select(
            InventoryStock,
            InventoryItem,
            ordered,
            expired,
            SupplierItem.pack_size,
            SupplierItem.last_price_paise,
            Supplier.id,
            Supplier.code,
            Supplier.name,
        )
        .join(InventoryItem, InventoryItem.id == InventoryStock.item_id)
        .outerjoin(on_order, on_order.c.item_id == InventoryStock.item_id)
        .outerjoin(SupplierItem, and_(SupplierItem.item_id == InventoryStock.item_id, SupplierItem.is_preferred))
        .outerjoin(Supplier, and_(Supplier.id == SupplierItem.supplier_id, Supplier.is_active))
        .where(
            InventoryStock.outlet_id == outlet_id,
            InventoryItem.is_active,
            InventoryStock.reorder_level > 0,
            usable < InventoryStock.reorder_level,
            target - usable - ordered > 0,  # covered by what is on order: not suggested again
        )
        .order_by(InventoryItem.code)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    out = []
    for stock, item, on, gone, pack, price, sid, scode, sname in (await session.execute(stmt)).tuples():
        pack_size = pack if sid is not None else None  # an inactive preferred supplier: no source to suggest
        free = stock.on_hand - int(gone) - stock.reserved
        need, packs = suggest(free, stock.reorder_level, int(on), pack_size, stock.par_level)
        goal, source = target_of(stock.reorder_level, stock.par_level)
        out.append(
            Suggestion(
                item=item,
                stock=stock,
                on_order=int(on),
                expired=int(gone),
                target=goal,
                target_source=source,
                need=need,
                packs=packs,
                supplier_id=sid,
                supplier_code=scode,
                supplier_name=sname,
                pack_size=pack_size,
                last_price_paise=price if sid is not None else None,
            )
        )
    return out
