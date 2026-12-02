"""
PURPOSE:    The ONE definition of "expired" (Phase 8c-2 Part 0, ADR 0037), as SQL expressions over the database
            functions of migration 0038: deduction, the availability check, receiving, the expiry job and the
            valuation report all build their predicate here, never their own date arithmetic.
            - use-by is INCLUSIVE: usable through the whole of `expires_on` in the outlet's local date, expired from
              the next local midnight; no use-by date = never expires;
            - "today" is the DB clock (now(): the transaction's start) in the outlet's own time zone, never the app
              server's clock (a skewed pod cannot sell yesterday's milk).
LAYER:      modules / inventory (persistence helpers)
DEPENDS ON: inventory.models (InventoryBatch, InventoryStock), migration 0038 (outlet_local_date,
            inventory_batch_expired)
USED BY:    inventory.stock (Movements.lock / take), purchasing.receiving, inventory.expiry_watch,
            inventory.valuation_report, purchasing.suggestions
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import BigInteger, Boolean, ColumnElement, Date, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.models import InventoryBatch, InventoryStock


def outlet_local_date(outlet_id: Any) -> ColumnElement[Any]:
    """Today at the outlet (DB clock, the outlet's time zone)."""
    return func.outlet_local_date(outlet_id, type_=Date)


def batch_expired(batch: Any = InventoryBatch) -> ColumnElement[bool]:
    """`batch` (the model or an alias) is past its use-by date at its outlet."""
    return func.inventory_batch_expired(batch.expires_on, batch.outlet_id, type_=Boolean)


def expired_qty(stock: Any = InventoryStock) -> ColumnElement[int]:
    """
    How much of `stock`'s on_hand sits in expired batches (0 if none): the SQL function stock_expired_qty (migration
    0040, the one the shared sold-out rule uses). For READS only: inside a FOR UPDATE statement it would read an old
    snapshot (inventory.stock module docstring). PERF: ix_inventory_batches_open.
    """
    return func.stock_expired_qty(stock.outlet_id, stock.item_id, type_=BigInteger)


async def local_today(session: AsyncSession, outlet_id: uuid.UUID) -> Any:
    """The outlet's local date, read from the database (None: no such outlet)."""
    return await session.scalar(select(outlet_local_date(outlet_id)))
