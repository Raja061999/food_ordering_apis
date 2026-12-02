"""
PURPOSE:    StockPort: the saga's "reserve stock" / "release stock" step, and (5c) an order's line change
            (`replace`: modify, cancel). Phase 8a: `stock_port()` returns the real adapter
            (inventory.stock.InventoryStockPort: recipes, holds, FEFO batches); NoStockTracking stays for tests that
            need a port with no inventory behind it.
LAYER:      modules / checkout (port)
DEPENDS ON: stdlib, SQLAlchemy session type
USED BY:    checkout.states (ReserveStock step, compensation), orders.changes (modify / cancel, 5c)

HOW TO EXTEND: another adapter (an external WMS) implements the same three methods and is returned here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class StockLine:
    variant_id: uuid.UUID
    qty: int


class StockUnavailableError(Exception):
    """A line cannot be reserved (Phase 8): the saga compensates with OUT_OF_STOCK."""


class StockPort(Protocol):
    async def reserve(self, session: AsyncSession, key: str, outlet_id: uuid.UUID, lines: Sequence[StockLine]) -> str:
        """Hold the lines under idempotency `key`; returns a hold id. Same key again = the same hold (no double)."""
        ...

    async def release(self, session: AsyncSession, hold_id: str) -> None:
        """Give the hold back (idempotent)."""
        ...

    async def replace(
        self, session: AsyncSession, order_id: uuid.UUID, old: Sequence[StockLine], new: Sequence[StockLine]
    ) -> None:
        """
        5c: an order's lines change from `old` to `new` (modify), or to nothing (cancel), in the caller's transaction.
        ONE call with both sides: the adapter computes the per-variant delta itself (stock_delta) and can lock the
        stock rows in variant-id order (Phase 8: no deadlock between two modifies). Raises StockUnavailableError
        when an increase cannot be held; the caller's transaction then rolls back everything.
        """
        ...

    async def replace_shortage(
        self, session: AsyncSession, order_id: uuid.UUID, new: Sequence[StockLine]
    ) -> list[uuid.UUID]:
        """
        8c-3b: what `replace(order, ..., new)` would refuse NOW, read-only (no lock, no write): the ingredients whose
        NET increase over the order's hold exceeds the free stock. The modify PREVIEW shows it, so preview and modify
        give the same answer on the same state (modify's own check under the locks stays authoritative).
        """
        ...


class NoStockTracking:
    """Until Phase 8: nothing is tracked, so nothing is held; the hold id records that fact on the saga."""

    async def reserve(self, session: AsyncSession, key: str, outlet_id: uuid.UUID, lines: Sequence[StockLine]) -> str:
        return f"untracked:{key}"

    async def release(self, session: AsyncSession, hold_id: str) -> None:
        return None

    async def replace(
        self, session: AsyncSession, order_id: uuid.UUID, old: Sequence[StockLine], new: Sequence[StockLine]
    ) -> None:
        return None

    async def replace_shortage(
        self, session: AsyncSession, order_id: uuid.UUID, new: Sequence[StockLine]
    ) -> list[uuid.UUID]:
        return []


def stock_delta(old: Sequence[StockLine], new: Sequence[StockLine]) -> list[StockLine]:
    """Per-variant change new - old (positive = take more, negative = give back), zeros dropped, in variant-id order."""
    qty: dict[uuid.UUID, int] = {}
    for line in new:
        qty[line.variant_id] = qty.get(line.variant_id, 0) + line.qty
    for line in old:
        qty[line.variant_id] = qty.get(line.variant_id, 0) - line.qty
    return [StockLine(v, q) for v, q in sorted(qty.items(), key=lambda kv: str(kv[0])) if q != 0]


def stock_port() -> StockPort:
    """The adapter in force (module-level so tests can substitute a failing one): Phase 8a's inventory."""
    from app.modules.inventory.stock import InventoryStockPort  # noqa: PLC0415 - inventory imports StockLine from here

    return InventoryStockPort()
