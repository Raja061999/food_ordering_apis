"""
PURPOSE:    Wastage (Phase 8b-2, ADR 0035): stock thrown away at an outlet with a reason, taken by the item's rule or
            from ONE named batch (the expired one), never below what open orders hold, valued at batch cost. One
            transaction: the WASTAGE ledger rows, the append-only entry, StockLow, WastageRecorded (outbox), the audit.
            Also the outlet's wastage list with totals per reason.
LAYER:      modules / inventory (application)
DEPENDS ON: inventory (models, stock.Movements, events, errors), audit
USED BY:    inventory.router_admin

RULES:
  - who: `inventory:wastage` at the outlet (kitchen / inventory managers); reads `inventory:read`;
  - never below reserved (409 STOCK_BELOW_RESERVED); a named batch must be this outlet's, this item's, and hold the
    quantity (422 WASTAGE_INVALID); TRANSIT_LOSS is never recorded by hand (it comes from a short transfer receipt);
  - value = what the batches were worth before minus after (rounded values, so the books never drift); quantities
    from batches without a known cost are counted in `unvalued_qty`.
CONCURRENCY: the stock row FOR UPDATE (the same lock as holds, consumption, adjustments, goods in): a wastage racing
             checkouts can never take what they hold.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from app.common.ids import uuid7
from app.common.static_data.inventory import MANUAL_WASTE_REASONS, DeductionRule, LedgerKind, WasteReason
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.uow import UnitOfWork
from app.messaging.outbox import write_outbox_events
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.inventory.errors import StockBelowReservedError, WastageInvalidError
from app.modules.inventory.events import wastage_recorded
from app.modules.inventory.models import InventoryBatch, InventoryItem, WastageEntry
from app.modules.inventory.stock import Movements, Taken
from app.modules.outlets.models import Outlet


def valued(taken: list[Taken]) -> tuple[int, int]:
    """(value at cost of what was taken, the quantity that came from batches with no known cost)."""
    return (
        sum(t.value_paise for t in taken if t.value_paise is not None),
        sum(t.qty for t in taken if t.value_paise is None),
    )


@dataclass(frozen=True, slots=True)
class WastageTotals:
    reason: str
    value_paise: int  # no quantity: items differ in unit (g / ml / pcs), a sum of them means nothing
    entries: int


class WastageService:
    """Record and list wastage (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snap(self, *, outlet_id: uuid.UUID, item_id: uuid.UUID, **_: Any) -> dict[str, Any] | None:
        row = await self.uow.session.execute(
            select(InventoryItem.code).where(InventoryItem.id == item_id)  # the stock row is in the ledger already
        )
        return {"outlet_id": str(outlet_id), "item": row.scalar_one_or_none()}

    @audit_log(
        "inventory.wastage", entity="inventory_item", entity_arg="item_id", snapshot="_snap", snapshot_kwargs=True
    )
    async def record(
        self,
        *,
        outlet_id: uuid.UUID,
        item_id: uuid.UUID,
        qty: int,
        reason: WasteReason,
        note: str | None,
        batch_id: uuid.UUID | None,
    ) -> WastageEntry:
        if reason not in MANUAL_WASTE_REASONS:
            raise WastageInvalidError("TRANSIT_LOSS is recorded by a short transfer receipt, not by hand.")
        session = self.uow.session
        outlet = await session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")
        item = await session.get(InventoryItem, item_id)
        if item is None:
            raise NotFoundError("Item not found")
        m = Movements(session, "wastage")
        stock = (await m.lock(outlet_id, [item_id])).get(item_id)  # LOCK: the stock row
        if stock is None:
            raise NotFoundError("This outlet has no stock of the item")
        if stock.on_hand - qty < stock.reserved:
            raise StockBelowReservedError(
                f"{stock.reserved} are held by open orders; at most {stock.on_hand - stock.reserved} can be wasted."
            )
        entry_id = uuid7()
        ref, actor = ("wastage", entry_id), ("ADMIN", self.actor.subject_id)
        if batch_id is not None:
            batch = await session.get(InventoryBatch, batch_id, populate_existing=True)  # under the stock row lock
            if batch is None or (batch.outlet_id, batch.item_id) != (outlet_id, item_id) or batch.qty_remaining < qty:
                raise WastageInvalidError("That batch is not this item's here, or holds less than that.")
            taken = [m.take_batch(stock, batch, qty, LedgerKind.WASTAGE, ref=ref, actor=actor, reason=reason.value)]
        else:
            taken = await m.take(
                stock,
                qty,
                DeductionRule(item.deduction_rule),
                LedgerKind.WASTAGE,
                ref=ref,
                actor=actor,
                release_reserved=False,
                reason=reason.value,
            )
        value, unvalued = valued(taken)
        entry = WastageEntry(  # born complete: the table is append-only
            id=entry_id,
            outlet_id=outlet_id,
            item_id=item_id,
            qty=qty,
            reason=reason.value,
            note=note,
            value_paise=value,
            unvalued_qty=unvalued,
            batch_id=batch_id,
            actor_id=self.actor.subject_id,
        )
        session.add(entry)
        await session.flush()
        await m.watch_levels([stock])
        await write_outbox_events(session, [wastage_recorded(entry)])
        return entry

    # ------------------------------------------------------------------ reads
    def _filtered(self, stmt: Any, outlet_id: uuid.UUID, reason: WasteReason | None, since: datetime | None) -> Any:
        stmt = stmt.where(WastageEntry.outlet_id == outlet_id)
        if reason is not None:
            stmt = stmt.where(WastageEntry.reason == reason.value)
        if since is not None:
            stmt = stmt.where(WastageEntry.created_at >= since)
        return stmt

    async def entries(
        self,
        outlet_id: uuid.UUID,
        *,
        reason: WasteReason | None,
        since: datetime | None,
        before: uuid.UUID | None,
        limit: int,
    ) -> list[tuple[WastageEntry, InventoryItem]]:
        """Newest first, keyset on id (UUIDv7). PERF: ix_wastage_entries_outlet."""
        stmt = self._filtered(
            select(WastageEntry, InventoryItem).join(InventoryItem, InventoryItem.id == WastageEntry.item_id),
            outlet_id,
            reason,
            since,
        )
        if before is not None:
            stmt = stmt.where(WastageEntry.id < before)
        rows = await self.uow.session.execute(stmt.order_by(WastageEntry.id.desc()).limit(limit))
        return [(e, i) for e, i in rows.tuples()]

    async def totals(
        self, outlet_id: uuid.UUID, *, reason: WasteReason | None, since: datetime | None
    ) -> list[WastageTotals]:
        stmt = self._filtered(
            select(
                WastageEntry.reason,
                func.sum(WastageEntry.value_paise),
                func.count(),
            ).group_by(WastageEntry.reason),
            outlet_id,
            reason,
            since,
        )
        rows = await self.uow.session.execute(stmt.order_by(WastageEntry.reason))
        return [WastageTotals(r, int(v), int(n)) for r, v, n in rows.tuples()]
