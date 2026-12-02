"""
PURPOSE:    Stock counts (Phase 8c-1, ADR 0036): a physical count of an outlet's ingredients, counted BLIND, reviewed
            and posted. OPEN (each counted line keeps the system quantity at that moment) -> SUBMITTED (variances
            shown) -> POSTED (counted - system applied to TODAY's stock: COUNT_IN batches, COUNT_OUT by the item's
            rule) or CANCELLED. Each step is ONE transaction with its audit row; posting writes the ledger rows,
            StockLow and StockCounted (outbox).
LAYER:      modules / inventory (application)
DEPENDS ON: inventory (models, stock.Movements, valuation, wastage.valued, events, errors), audit, config
USED BY:    inventory.router_admin

RULES:
  - who: `inventory:adjust` at the outlet opens, counts, submits, posts, cancels; reads `inventory:read`;
  - one live (OPEN / SUBMITTED) count per outlet (409 COUNT_ALREADY_OPEN; uq_stock_counts_live_outlet backs it):
    two counts of one item would apply its difference twice;
  - no freezing: the kitchen keeps cooking while people count. What a line applies is counted - system AT THE
    MOMENT IT WAS COUNTED, added to today's stock, so the movements in between are kept, never overwritten;
  - submit: every line counted (422 COUNT_INVALID); post: never below what open orders hold (409
    STOCK_BELOW_RESERVED, listing the items: post after those orders cook, or recount);
  - four eyes: losses + gains at cost above INVENTORY_COUNT_REVIEW_PAISE, or any difference of unknown cost, must be
    posted by someone who neither opened, counted nor submitted the count (403 COUNT_SELF_APPROVAL; CHECK four_eyes
    covers opener and submitter in the DB);
  - value: a loss is valued at batch cost (value before minus after, no drift); a gain becomes a COUNT batch costed
    at the cost per unit of the newest costed batch still on the shelf here (none: no cost, it counts as unvalued).
CONCURRENCY (CONCURRENCY.md): counting a line takes the count row FOR SHARE (counters work in parallel; submit /
             post / cancel take it FOR UPDATE and wait for them). Posting locks the count row FIRST, then the
             outlet's stock rows in item-id order (the same order as holds and consumption): no cycle.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import BigInteger, Integer, Uuid, column, func, select, update, values
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.static_data.inventory import (
    COUNT_TRANSITIONS,
    MAX_COUNT_LINES,
    BatchSource,
    CountStatus,
    DeductionRule,
    LedgerKind,
)
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.messaging.outbox import write_outbox_events
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.inventory.errors import (
    CountAlreadyOpenError,
    CountInvalidError,
    CountSelfApprovalError,
    InvalidCountTransitionError,
    StaleCountError,
    StockBelowReservedError,
)
from app.modules.inventory.events import stock_counted
from app.modules.inventory.models import InventoryBatch, InventoryItem, InventoryStock, StockCount, StockCountLine
from app.modules.inventory.stock import Movements
from app.modules.inventory.valuation import value_at_rate
from app.modules.inventory.wastage import valued
from app.modules.outlets.models import Outlet

log = get_logger()


def needs_review(loss_paise: int, gain_paise: int, unvalued_qty: int, limit_paise: int) -> bool:
    """Four eyes when the count moves more value than the limit, or any difference whose cost nobody knows."""
    return loss_paise + gain_paise > limit_paise or unvalued_qty > 0


class CountLifecycle:
    """
    PATTERN:      State machine (table-driven), like PoLifecycle / TransferLifecycle: COUNT_TRANSITIONS
                  (static_data.inventory) lists the legal moves; `move()` is the only status change; `locked()` the
                  first lock of every step.
    WHY:          counters, the submitter and the reviewer act on one count through different routes at different
                  times; one table + one guard under the count's row lock means a posted count is never posted again
                  (its differences would apply twice), a cancelled one never posted, and lines never change after
                  submit (the reviewer approves what they saw).
    HOW TO EXTEND: a new status (e.g. RECOUNT: sent back to the counters) = a CountStatus member, its
                  COUNT_TRANSITIONS row, the CHECK on stock_counts.status (+ the live-count index if it is live) and
                  the step that moves into it via `move()`.
    USED BY:      CountService (record / submit / post / cancel).
    """

    def __init__(self, session: Any) -> None:
        self.session = session

    async def locked(
        self, outlet_id: uuid.UUID, count_id: uuid.UUID, version: int | None, *, shared: bool = False
    ) -> StockCount:
        """The count FOR UPDATE (FOR SHARE when `shared`); 404 for another outlet's; 409 on a stale version."""
        row: StockCount | None = await self.session.scalar(
            select(StockCount)
            .where(StockCount.id == count_id)
            .with_for_update(read=shared)
            .execution_options(populate_existing=True)
        )
        if row is None or row.outlet_id != outlet_id:
            raise NotFoundError("Stock count not found")
        if version is not None and row.version != version:
            raise StaleCountError(f"The count is at version {row.version}; reload it and retry.")
        return row

    @staticmethod
    def check(count: StockCount, to: CountStatus) -> None:
        current = CountStatus(count.status)
        if to not in COUNT_TRANSITIONS[current]:
            raise InvalidCountTransitionError(f"A {current} count cannot become {to}.")

    @classmethod
    def move(cls, count: StockCount, to: CountStatus) -> None:
        cls.check(count, to)
        count.status = to.value


@dataclass(frozen=True, slots=True)
class Applied:
    """What posting one line did: the signed quantity, its value at cost, the part of unknown cost."""

    qty: int
    value_paise: int
    unvalued_qty: int


class CountService:
    """Open, count, submit, post, cancel and read stock counts (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor
        self.lifecycle = CountLifecycle(uow.session)

    async def _snap(self, count_id: uuid.UUID, **_: Any) -> dict[str, Any] | None:
        row = await self.uow.session.get(StockCount, count_id, populate_existing=True)
        if row is None:
            return None
        return {
            "status": row.status,
            "outlet_id": str(row.outlet_id),
            "loss_value_paise": row.loss_value_paise,
            "gain_value_paise": row.gain_value_paise,
            "needs_review": row.needs_review,
        }

    # ------------------------------------------------------------------ reads
    async def counts(
        self, outlet_id: uuid.UUID, *, status: CountStatus | None, before: uuid.UUID | None, limit: int
    ) -> list[StockCount]:
        """Newest first, keyset on id (UUIDv7). PERF: ix_stock_counts_outlet."""
        stmt = select(StockCount).where(StockCount.outlet_id == outlet_id)
        if status is not None:
            stmt = stmt.where(StockCount.status == status.value)
        if before is not None:
            stmt = stmt.where(StockCount.id < before)
        return list((await self.uow.session.scalars(stmt.order_by(StockCount.id.desc()).limit(limit))).all())

    async def count(
        self, outlet_id: uuid.UUID, count_id: uuid.UUID
    ) -> tuple[StockCount, list[tuple[StockCountLine, InventoryItem]]]:
        row = await self.uow.session.get(StockCount, count_id, populate_existing=True)
        if row is None or row.outlet_id != outlet_id:
            raise NotFoundError("Stock count not found")
        lines = await self.uow.session.execute(  # PERF: uq_stock_count_lines_count_item (prefix)
            select(StockCountLine, InventoryItem)
            .join(InventoryItem, InventoryItem.id == StockCountLine.item_id)
            .where(StockCountLine.count_id == count_id)
            .order_by(InventoryItem.code)
            .execution_options(populate_existing=True)
        )
        return row, [(ln, i) for ln, i in lines.tuples()]

    # ------------------------------------------------------------------ open
    async def _scope(self, outlet_id: uuid.UUID, item_ids: Sequence[uuid.UUID] | None) -> list[uuid.UUID]:
        session = self.uow.session
        if item_ids is None:  # a full count: every active item this outlet holds stock of
            ids = list(
                (
                    await session.scalars(  # PERF: uq_inventory_stock_outlet_item (prefix) + item PK probes
                        select(InventoryStock.item_id)
                        .join(InventoryItem, InventoryItem.id == InventoryStock.item_id)
                        .where(InventoryStock.outlet_id == outlet_id, InventoryItem.is_active)
                        .limit(MAX_COUNT_LINES + 1)
                    )
                ).all()
            )
            if not ids:
                raise CountInvalidError("This outlet holds no stock to count.")
            if len(ids) > MAX_COUNT_LINES:
                raise CountInvalidError(f"More than {MAX_COUNT_LINES} items: count them in parts (choose the items).")
            return ids
        if not item_ids or len(item_ids) > MAX_COUNT_LINES or len(set(item_ids)) != len(item_ids):
            raise CountInvalidError(f"1 to {MAX_COUNT_LINES} ingredients, each once.")
        found = (
            await session.scalars(
                select(InventoryItem.id).where(InventoryItem.id.in_(list(item_ids)), InventoryItem.is_active)
            )
        ).all()
        if len(found) != len(item_ids):
            raise CountInvalidError("Unknown or inactive ingredient.")
        return list(item_ids)

    @audit_log("inventory.count.open", entity="stock_count", entity_arg="count_id", snapshot="_snap")
    async def open(
        self, *, count_id: uuid.UUID, outlet_id: uuid.UUID, item_ids: Sequence[uuid.UUID] | None, note: str | None
    ) -> StockCount:
        session = self.uow.session
        outlet = await session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")
        ids = await self._scope(outlet_id, item_ids)
        count = StockCount(
            id=count_id,
            outlet_id=outlet_id,
            status=CountStatus.OPEN.value,
            full=item_ids is None,
            note=note,
            opened_by=self.actor.subject_id,
        )
        try:
            async with session.begin_nested():
                session.add(count)
                await session.flush()  # uq_stock_counts_live_outlet: one live count per outlet
        except IntegrityError:
            raise CountAlreadyOpenError() from None
        session.add_all([StockCountLine(id=uuid7(), count_id=count_id, item_id=i) for i in ids])
        await session.flush()
        log.info("inventory.count_opened", count_id=str(count_id), lines=len(ids), full=count.full)
        return count

    # ------------------------------------------------------------------ count
    @audit_log("inventory.count.record", entity="stock_count", entity_arg="count_id", snapshot="_snap")
    async def record(self, *, outlet_id: uuid.UUID, count_id: uuid.UUID, counted: Mapping[uuid.UUID, int]) -> int:
        """Counted quantities for some lines (a recount overwrites); each keeps the system quantity of this moment."""
        session = self.uow.session
        count = await self.lifecycle.locked(outlet_id, count_id, None, shared=True)  # LOCK: the count, FOR SHARE
        if count.status != CountStatus.OPEN:
            raise InvalidCountTransitionError(f"A {count.status} count takes no more counting.")
        given = values(column("item_id", Uuid), column("qty", Integer), name="given").data(list(counted.items()))
        now_there = (  # no lock: the committed quantity at this moment is what the count compares to
            select(InventoryStock.on_hand)
            .where(InventoryStock.outlet_id == outlet_id, InventoryStock.item_id == StockCountLine.item_id)
            .scalar_subquery()
        )
        done = await session.execute(  # ONE statement for any number of lines (PERF: uq_stock_count_lines_count_item)
            update(StockCountLine)
            .where(StockCountLine.count_id == count_id, StockCountLine.item_id == given.c.item_id)
            .values(  # the four together (CHECK counted_together)
                counted_qty=given.c.qty,
                system_qty=func.coalesce(now_there, 0),
                counted_by=self.actor.subject_id,
                counted_at=func.clock_timestamp(),  # when it was written, not when the transaction began
            )
            .returning(StockCountLine.item_id)
            .execution_options(synchronize_session=False)
        )
        if len(done.all()) != len(counted):
            raise CountInvalidError("Only items on this count can be counted.")  # the step rolls back
        return len(counted)

    # ------------------------------------------------------------------ submit
    @audit_log("inventory.count.submit", entity="stock_count", entity_arg="count_id", snapshot="_snap")
    async def submit(self, *, outlet_id: uuid.UUID, count_id: uuid.UUID, version: int) -> StockCount:
        session = self.uow.session
        count = await self.lifecycle.locked(outlet_id, count_id, version)  # LOCK: the count (counters finished)
        self.lifecycle.check(count, CountStatus.SUBMITTED)
        missing = await session.scalar(
            select(func.count())
            .select_from(StockCountLine)
            .where(StockCountLine.count_id == count_id, StockCountLine.counted_qty.is_(None))
        )
        if missing:
            raise CountInvalidError(f"{missing} line(s) are not counted yet.")
        self.lifecycle.move(count, CountStatus.SUBMITTED)
        count.submitted_by = self.actor.subject_id  # with the status (CHECK submitted_has_by)
        count.submitted_at = func.clock_timestamp()  # under the lock: after every counter that got in first
        await session.flush()
        await session.refresh(count)
        return count

    # ------------------------------------------------------------------ post
    async def _latest_costs(
        self, outlet_id: uuid.UUID, item_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """
        Per item: (cost, received) of the most recently received COSTED batch still on the shelf here, if any (ONE
        statement). Shelf batches only: the cost the outlet pays now, and the partial index covers them.
        """
        if not item_ids:
            return {}
        rows = await self.uow.session.execute(  # PERF: ix_inventory_batches_open (partial: non-empty batches)
            select(InventoryBatch.item_id, InventoryBatch.cost_paise, InventoryBatch.qty_received)
            .where(
                InventoryBatch.outlet_id == outlet_id,
                InventoryBatch.item_id.in_(list(item_ids)),
                InventoryBatch.qty_remaining > 0,
                InventoryBatch.cost_paise.is_not(None),
            )
            .order_by(InventoryBatch.item_id, InventoryBatch.received_at.desc(), InventoryBatch.id.desc())
            .distinct(InventoryBatch.item_id)
        )
        return {i: (c, q) for i, c, q in rows.tuples() if c is not None}

    @audit_log("inventory.count.post", entity="stock_count", entity_arg="count_id", snapshot="_snap")
    async def post(self, *, outlet_id: uuid.UUID, count_id: uuid.UUID, version: int) -> StockCount:
        session = self.uow.session
        count = await self.lifecycle.locked(outlet_id, count_id, version)  # LOCK 1: the count
        self.lifecycle.move(count, CountStatus.POSTED)
        # with the status, never after it: any flush in between must already satisfy CHECK posted_complete
        count.posted_by = self.actor.subject_id
        count.posted_at = func.now()
        count.loss_value_paise, count.gain_value_paise, count.needs_review = 0, 0, False
        lines = list(
            (
                await session.scalars(
                    select(StockCountLine)
                    .where(StockCountLine.count_id == count_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        delta = {ln.item_id: (ln.counted_qty or 0) - (ln.system_qty or 0) for ln in lines}
        moving = [i for i, d in delta.items() if d]
        m = Movements(session, "count")
        stock = await m.lock(outlet_id, moving, create=True)  # LOCK 2: the stock rows, item-id order
        items = {
            i.id: i for i in (await session.scalars(select(InventoryItem).where(InventoryItem.id.in_(moving)))).all()
        }
        short = [items[i].code for i in moving if stock[i].on_hand + delta[i] < stock[i].reserved]
        if short:
            raise StockBelowReservedError(
                f"Open orders hold more than this count leaves of {', '.join(sorted(short))}: post it after they "
                "cook, or recount."
            )
        costs = await self._latest_costs(outlet_id, [i for i in moving if delta[i] > 0])
        ref, actor = ("stock_count", count.id), ("ADMIN", self.actor.subject_id)
        applied: dict[uuid.UUID, Applied] = {}
        for item_id in sorted(moving, key=str):
            applied[item_id] = await self._apply(m, stock[item_id], items[item_id], delta[item_id], costs, ref, actor)
        loss = sum(a.value_paise for a in applied.values() if a.qty < 0)
        gain = sum(a.value_paise for a in applied.values() if a.qty > 0)
        unvalued = sum(a.unvalued_qty for a in applied.values())
        review = needs_review(loss, gain, unvalued, self.container.settings.INVENTORY_COUNT_REVIEW_PAISE)
        if review and self.actor.subject_id in {count.opened_by, count.submitted_by, *(ln.counted_by for ln in lines)}:
            # the whole step rolls back; the DB CHECK four_eyes backs the opener / submitter
            raise CountSelfApprovalError()
        count.loss_value_paise, count.gain_value_paise, count.needs_review = loss, gain, review
        await session.flush()
        outcome = [
            (ln.item_id, a.qty, a.value_paise, a.unvalued_qty)
            for ln in lines
            for a in [applied.get(ln.item_id, Applied(0, 0, 0))]
        ]
        result = values(
            column("item_id", Uuid),
            column("qty", Integer),
            column("value", BigInteger),
            column("unvalued", Integer),
            name="result",
        ).data(outcome)
        await session.execute(  # ONE statement for every line (not one UPDATE per line)
            update(StockCountLine)
            .where(StockCountLine.count_id == count_id, StockCountLine.item_id == result.c.item_id)
            .values(applied_qty=result.c.qty, value_paise=result.c.value, unvalued_qty=result.c.unvalued)
            .execution_options(synchronize_session=False)
        )
        await m.watch_levels([stock[i] for i in sorted(moving, key=str)])
        await session.refresh(count)
        await write_outbox_events(session, [stock_counted(count, applied)])
        log.info("inventory.count_posted", count_id=str(count.id), moved=len(moving), review=review)
        return count

    @staticmethod
    async def _apply(
        m: Movements,
        stock: InventoryStock,
        item: InventoryItem,
        delta: int,
        costs: Mapping[uuid.UUID, tuple[int, int]],
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None],
    ) -> Applied:
        """One line's difference (the stock row is locked by the caller)."""
        if delta > 0:
            known = costs.get(item.id)
            cost = value_at_rate(delta, known[0], known[1]) if known else None
            batch = m.add_batch(stock, delta, BatchSource.COUNT, None, cost_paise=cost)  # its id is set already
            m.ledger(stock, LedgerKind.COUNT_IN, on_hand=delta, ref=ref, actor=actor, batch_id=batch.id, reason="count")
            return Applied(delta, cost or 0, 0 if known else delta)
        taken = await m.take(
            stock,
            -delta,
            DeductionRule(item.deduction_rule),
            LedgerKind.COUNT_OUT,
            ref=ref,
            actor=actor,
            release_reserved=False,
            reason="count",
        )
        value, unvalued = valued(taken)
        return Applied(delta, value, unvalued)

    # ------------------------------------------------------------------ cancel
    @audit_log("inventory.count.cancel", entity="stock_count", entity_arg="count_id", snapshot="_snap")
    async def cancel(self, *, outlet_id: uuid.UUID, count_id: uuid.UUID, version: int, reason: str) -> StockCount:
        """Nothing was applied before POSTED, so nothing comes back."""
        count = await self.lifecycle.locked(outlet_id, count_id, version)  # LOCK: the count
        self.lifecycle.move(count, CountStatus.CANCELLED)
        count.cancelled_by = self.actor.subject_id  # with the status (CHECK cancelled_has_canceller)
        count.cancel_reason = reason
        await self.uow.session.flush()
        await self.uow.session.refresh(count)
        return count
