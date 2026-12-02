"""
PURPOSE:    Inventory admin use cases (Phase 8a, ADR 0033): the ingredient catalogue and recipes (head office), an
            outlet's stock (list, one item with its open batches, the ledger), the reorder level (optimistic) and
            manual adjustments (a new batch up; FEFO / FIFO down, never below what open orders hold).
            Every write is audited (@audit_log: the audit row and the change commit together).
LAYER:      modules / inventory (application)
DEPENDS ON: inventory (models, stock.Movements, errors), catalog.models, audit, common.retry
USED BY:    inventory.router_admin

CONCURRENCY: an adjustment locks the stock row FOR UPDATE (the same lock as holds and consumption, item-id order);
             the reorder level is an OPTIMISTIC write (no lock: ORM version CAS + @retry_on_conflict; a client's
             `expected_version` that is already stale -> 409 STALE_VERSION, not retried).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.retry import retry_on_conflict
from app.common.static_data.inventory import BatchSource, DeductionRule, LedgerKind, Unit
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError, StaleVersionError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.catalog.models import ProductVariant
from app.modules.inventory.errors import ParBelowReorderError, RecipeInvalidError, StockBelowReservedError
from app.modules.inventory.models import (
    InventoryBatch,
    InventoryItem,
    InventoryStock,
    RecipeLine,
    StockLedgerEntry,
)
from app.modules.inventory.stock import Movements, lock_menu_inputs
from app.modules.outlets.models import Outlet

ITEM_FIELDS = ("name", "deduction_rule", "is_active", "expiry_warn_days")


class InventoryService:
    """Inventory admin use cases (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor

    # ------------------------------------------------------------------ snapshots (audit)
    async def _snap_item(self, item_id: uuid.UUID) -> dict[str, Any] | None:
        item = await self.uow.session.get(InventoryItem, item_id, populate_existing=True)
        if item is None:
            return None
        return {
            "code": item.code,
            "name": item.name,
            "unit": item.unit,
            "rule": item.deduction_rule,
            "active": item.is_active,
        }

    async def _snap_recipe(self, variant_id: uuid.UUID) -> dict[str, Any] | None:
        rows = await self.uow.session.execute(
            select(RecipeLine.item_id, RecipeLine.qty).where(RecipeLine.variant_id == variant_id)
        )
        return {"lines": sorted([str(i), q] for i, q in rows.tuples())}

    async def _snap_stock(self, *, outlet_id: uuid.UUID, item_id: uuid.UUID, **_: Any) -> dict[str, Any] | None:
        stock = await self._stock_row(outlet_id, item_id)
        if stock is None:
            return None
        return {
            "on_hand": stock.on_hand,
            "reserved": stock.reserved,
            "reorder_level": stock.reorder_level,
            "par_level": stock.par_level,
        }

    # ------------------------------------------------------------------ items (head office)
    async def items(self, *, active_only: bool, limit: int) -> list[InventoryItem]:
        stmt = select(InventoryItem)
        if active_only:
            stmt = stmt.where(InventoryItem.is_active)
        rows = await self.uow.session.scalars(stmt.order_by(InventoryItem.code).limit(limit))
        return list(rows.all())

    async def item(self, item_id: uuid.UUID) -> InventoryItem:
        item = await self.uow.session.get(InventoryItem, item_id, populate_existing=True)
        if item is None:
            raise NotFoundError("Item not found")
        return item

    @audit_log("inventory.item.create", entity="inventory_item", entity_arg=None, snapshot="_snap_item")
    async def create_item(self, *, code: str, name: str, unit: Unit, deduction_rule: DeductionRule) -> InventoryItem:
        item = InventoryItem(
            code=code, name=name, unit=unit, deduction_rule=deduction_rule, created_by=self.actor.subject_id
        )
        self.uow.session.add(item)
        try:
            async with self.uow.session.begin_nested():
                await self.uow.session.flush()
        except IntegrityError:
            raise ConflictError("An item with this code already exists.") from None  # uq_inventory_items_code
        await self.uow.session.refresh(item)
        return item

    @audit_log("inventory.item.update", entity="inventory_item", entity_arg="item_id", snapshot="_snap_item")
    async def update_item(
        self, *, item_id: uuid.UUID, changes: dict[str, Any], expected_version: int | None
    ) -> InventoryItem:
        """Name / rule / active / expiry warning days (8c-2). The unit never changes (every quantity is in it)."""
        item = await self.item(item_id)
        if expected_version is not None and item.version != expected_version:
            raise StaleVersionError(f"The item is at version {item.version}; reload it and retry.")
        for key, value in changes.items():
            if key in ITEM_FIELDS:
                setattr(item, key, value)
        item.updated_by = self.actor.subject_id
        await self.uow.session.flush()  # ORM version CAS: a concurrent edit -> StaleDataError -> 409
        await self.uow.session.refresh(item)
        return item

    # ------------------------------------------------------------------ recipes (head office)
    async def recipe(self, variant_id: uuid.UUID) -> list[tuple[RecipeLine, InventoryItem]]:
        await self._variant(variant_id)
        rows = await self.uow.session.execute(
            select(RecipeLine, InventoryItem)
            .join(InventoryItem, InventoryItem.id == RecipeLine.item_id)
            .where(RecipeLine.variant_id == variant_id)
            .order_by(InventoryItem.code)
        )
        return [(r, i) for r, i in rows.tuples()]

    async def _variant(self, variant_id: uuid.UUID) -> None:
        if await self.uow.session.get(ProductVariant, variant_id) is None:
            raise NotFoundError("Variant not found")

    @audit_log("inventory.recipe.set", entity="product_variant", entity_arg="variant_id", snapshot="_snap_recipe")
    async def set_recipe(self, *, variant_id: uuid.UUID, lines: Sequence[tuple[uuid.UUID, int]]) -> None:
        """Replace the variant's recipe (empty = untracked again). Orders already holding stock keep their holds."""
        await self._variant(variant_id)
        item_ids = [i for i, _ in lines]
        if len(set(item_ids)) != len(item_ids):
            raise RecipeInvalidError("An ingredient appears twice; give it once with the total quantity.")
        if item_ids:
            active = set(
                (
                    await self.uow.session.scalars(
                        select(InventoryItem.id).where(InventoryItem.id.in_(item_ids), InventoryItem.is_active)
                    )
                ).all()
            )
            if active != set(item_ids):
                raise RecipeInvalidError("Unknown or inactive ingredient in the recipe.")
        # 8c-3b: thresholds change -> lock the old + new ingredients' stock rows everywhere, ALWAYS bump after commit
        await lock_menu_inputs(self.uow.session, variant_ids=[variant_id], item_ids=item_ids, bump="recipe")
        await self.uow.session.execute(delete(RecipeLine).where(RecipeLine.variant_id == variant_id))
        self.uow.session.add_all([RecipeLine(variant_id=variant_id, item_id=i, qty=q) for i, q in lines])
        await self.uow.session.flush()

    # ------------------------------------------------------------------ outlet stock (reads)
    async def outlet(self, outlet_id: uuid.UUID) -> None:
        """404 for an unknown outlet (a global grant passes the permission check for any id)."""
        await self._outlet(outlet_id)

    async def _outlet(self, outlet_id: uuid.UUID) -> None:
        outlet = await self.uow.session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")

    async def _stock_row(self, outlet_id: uuid.UUID, item_id: uuid.UUID) -> InventoryStock | None:
        row: InventoryStock | None = await self.uow.session.scalar(
            select(InventoryStock)
            .where(InventoryStock.outlet_id == outlet_id, InventoryStock.item_id == item_id)
            .execution_options(populate_existing=True)
        )
        return row

    async def stock(
        self, outlet_id: uuid.UUID, *, low_only: bool, limit: int
    ) -> list[tuple[InventoryStock, InventoryItem]]:
        """PERF: uq_inventory_stock_outlet_item (outlet prefix) + items by PK."""
        await self._outlet(outlet_id)
        stmt = (
            select(InventoryStock, InventoryItem)
            .join(InventoryItem, InventoryItem.id == InventoryStock.item_id)
            .where(InventoryStock.outlet_id == outlet_id)
        )
        if low_only:
            stmt = stmt.where(InventoryStock.on_hand - InventoryStock.reserved < InventoryStock.reorder_level)
        rows = await self.uow.session.execute(stmt.order_by(InventoryItem.code).limit(limit))
        return [(s, i) for s, i in rows.tuples()]

    async def stock_item(
        self, outlet_id: uuid.UUID, item_id: uuid.UUID
    ) -> tuple[InventoryStock, InventoryItem, list[InventoryBatch]]:
        item = await self.item(item_id)
        stock = await self._stock_row(outlet_id, item_id)
        if stock is None:
            raise NotFoundError("This outlet has no stock of the item yet")
        batches = await self.uow.session.scalars(  # PERF: ix_inventory_batches_open
            select(InventoryBatch)
            .where(
                InventoryBatch.outlet_id == outlet_id,
                InventoryBatch.item_id == item_id,
                InventoryBatch.qty_remaining > 0,
            )
            .order_by(InventoryBatch.expires_on.nulls_last(), InventoryBatch.received_at, InventoryBatch.id)
        )
        return stock, item, list(batches.all())

    async def ledger(
        self, outlet_id: uuid.UUID, item_id: uuid.UUID, *, before: uuid.UUID | None, limit: int
    ) -> list[StockLedgerEntry]:
        """Newest first, keyset on id (UUIDv7 = creation order). PERF: ix_stock_ledger_outlet_item."""
        stmt = select(StockLedgerEntry).where(
            StockLedgerEntry.outlet_id == outlet_id, StockLedgerEntry.item_id == item_id
        )
        if before is not None:
            stmt = stmt.where(StockLedgerEntry.id < before)
        rows = await self.uow.session.scalars(stmt.order_by(StockLedgerEntry.id.desc()).limit(limit))
        return list(rows.all())

    # ------------------------------------------------------------------ outlet stock (writes)
    @retry_on_conflict()
    @audit_log(
        "inventory.stock.reorder_level",
        entity="inventory_stock",
        entity_arg="item_id",
        snapshot="_snap_stock",
        snapshot_kwargs=True,
    )
    async def set_reorder_level(
        self,
        *,
        outlet_id: uuid.UUID,
        item_id: uuid.UUID,
        reorder_level: int,
        expected_version: int | None,
        par_level: int | None = None,
        set_par: bool = False,
    ) -> InventoryStock:
        """
        OPTIMISTIC: no row lock; a hold / adjustment that won meanwhile bumps the version -> retried with jitter.
        8c-2: `set_par` = the body named par_level (null clears it); otherwise the par level is kept. The par level
        must stay >= the reorder level, whichever of the two moves (422 PAR_BELOW_REORDER; the CHECK backs it).
        """
        await self._outlet(outlet_id)
        stock = await self._stock_row(outlet_id, item_id)
        if stock is None:
            await self.item(item_id)
            # a level, not a quantity: free stock does not move (no menu-crossing tracking)
            await Movements(self.uow.session).lock(outlet_id, [item_id], create=True, track=False)
            stock = await self._stock_row(outlet_id, item_id)
            assert stock is not None  # noqa: S101 - just created
        if expected_version is not None and stock.version != expected_version:
            raise StaleVersionError(f"The stock row is at version {stock.version}; reload it and retry.")
        par = par_level if set_par else stock.par_level
        if par is not None and par < reorder_level:
            raise ParBelowReorderError(f"The par level ({par}) must be at least the reorder level ({reorder_level}).")
        stock.reorder_level = reorder_level
        stock.par_level = par
        try:
            async with self.uow.session.begin_nested():  # a CHECK breach must not poison the outer transaction
                await self.uow.session.flush()  # UPDATE ... WHERE version = :seen (StaleDataError -> retried)
        except IntegrityError as exc:
            if "ck_inventory_stock_par_level" in str(exc.orig):  # never a 500: the same answer as the check above
                raise ParBelowReorderError("The par level must be at least the reorder level.") from exc
            raise
        await Movements(self.uow.session).watch_levels([stock])
        await self.uow.session.refresh(stock)
        return stock

    @audit_log(
        "inventory.stock.adjust",
        entity="inventory_stock",
        entity_arg="item_id",
        snapshot="_snap_stock",
        snapshot_kwargs=True,
    )
    async def adjust(
        self,
        *,
        outlet_id: uuid.UUID,
        item_id: uuid.UUID,
        delta: int,
        reason: str,
        expires_on: date | None,
    ) -> InventoryStock:
        """
        delta > 0: a new batch (OPENING for an item's first stock here, else ADJUST_IN). delta < 0: taken by the
        item's rule (ADJUST_OUT per batch), never below what open orders hold (409 STOCK_BELOW_RESERVED).
        """
        await self._outlet(outlet_id)
        item = await self.item(item_id)
        m = Movements(self.uow.session)
        stock = (await m.lock(outlet_id, [item_id], create=True))[item_id]  # LOCK: the stock row
        ref = ("adjustment", uuid7())
        actor = ("ADMIN", self.actor.subject_id)
        if delta > 0:
            first = await self.uow.session.scalar(
                select(func.count())
                .select_from(StockLedgerEntry)
                .where(StockLedgerEntry.outlet_id == outlet_id, StockLedgerEntry.item_id == item_id)
            )
            batch = m.add_batch(stock, delta, BatchSource.OPENING if not first else BatchSource.ADJUSTMENT, expires_on)
            await self.uow.session.flush()
            kind = LedgerKind.OPENING if not first else LedgerKind.ADJUST_IN
            m.ledger(stock, kind, on_hand=delta, ref=ref, actor=actor, batch_id=batch.id, reason=reason)
        else:
            if stock.on_hand + delta < stock.reserved:
                raise StockBelowReservedError(
                    f"{stock.reserved} are held by open orders; at most {stock.on_hand - stock.reserved} can go."
                )
            await m.take(
                stock,
                -delta,
                DeductionRule(item.deduction_rule),
                LedgerKind.ADJUST_OUT,
                ref=ref,
                actor=actor,
                release_reserved=False,
                reason=reason,
            )
        await m.watch_levels([stock])
        await self.uow.session.refresh(stock)
        return stock
