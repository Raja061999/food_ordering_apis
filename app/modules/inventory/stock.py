"""
PURPOSE:    The real StockPort (Phase 8a, ADR 0033) and every quantity change of an outlet's stock:
            - reserve (checkout's ReserveStock step, a counter "send"): hold the order's ingredients;
            - release (checkout compensation) / replace (5c modify, cancel / reject / void: hold -> new lines);
            - consume (the `inventory-deduct` consumer when cooking starts): the hold becomes batch deductions;
            - adjust (an admin, `inventory:adjust`): a new batch up, or taken FEFO / FIFO down.
            Each change writes ledger rows (on_hand / reserved after) and may emit StockLow (once per crossing).
LAYER:      modules / inventory (domain + persistence)
DEPENDS ON: inventory (models, recipes, strategies, events, errors), checkout.stock (the port), orders.models,
            messaging.outbox (StockLow in the caller's transaction)
USED BY:    checkout.stock.stock_port() (saga, order changes, closing, POS void), pos.service (send),
            inventory.consumer, inventory.service, purchasing.receiving (Movements: GRN batches, 8b-1),
            inventory.wastage / inventory.transfers (Movements: take / take_batch / give_back, 8b-2)

CONCURRENCY (CONCURRENCY.md):
  - every quantity change locks the inventory_stock rows it touches FOR UPDATE, in ITEM-ID order: two checkouts
    sharing rice and chicken lock them in the same order (no deadlock); "100 buyers, stock 10" serialises on the row
    and exactly 10 holds fit (available = on_hand - reserved is read under the lock).
  - a hold is locked (FOR UPDATE) BEFORE the stock rows by release / replace / consume; reserve creates a new hold
    after them (it locks no existing hold), so there is no cycle.
  - batches are only written under their stock row's lock; their ORM version is a backstop (StaleDataError = a bug).
  - a reserve retried with the same key re-checks the key AFTER the locks: a duplicate that waited finds the hold.

EXPIRED STOCK (8c-2 Part 0, ADR 0037; `inventory.expiry` is the one definition): a hold needs FREE stock
(on_hand - held - expired); cooking takes usable batches only, an expired one solely when a hold placed before its
use-by midnight outlived the usable stock (metric + warning).
FREE IS READ AFTER THE LOCK (8c-3a Part 0, ADR 0038): in READ COMMITTED a statement that WAITED for a row lock returns
the row's new version, but its subqueries keep the statement's old snapshot. Reading the expired quantity inside the
FOR UPDATE statement let a hold that waited behind "expired stock added" count that stock as free (tested). So `lock`
only locks; `short` / `free` are the next statement (a new snapshot that sees every commit the lock waited for), by the
shared SQL rule (stock_shortage / stock_free_qty) the menu and the cart use too.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7
from app.common.static_data.inventory import (
    HOLD_KEY_CHECKOUT,
    HOLD_KEY_POS,
    BatchSource,
    DeductionRule,
    ExpiredBatches,
    HoldStatus,
    LedgerKind,
)
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import SalesChannel
from app.core.logging import get_logger
from app.core.metrics import INVENTORY_EXPIRED_CONSUMED, OVERLAY_BUMPS_SKIPPED
from app.messaging.outbox import write_outbox_events
from app.modules.catalog.overlay_cache import request_bump, request_bump_all
from app.modules.checkout.stock import StockLine, StockUnavailableError
from app.modules.inventory.availability import crossed, free, moves, shortage
from app.modules.inventory.events import stock_low
from app.modules.inventory.expiry import batch_expired
from app.modules.inventory.models import (
    InventoryBatch,
    InventoryItem,
    InventoryStock,
    RecipeLine,
    StockHold,
    StockHoldLine,
    StockLedgerEntry,
)
from app.modules.inventory.recipes import Needs, ingredient_needs
from app.modules.inventory.strategies import STRATEGIES
from app.modules.inventory.valuation import batch_value
from app.modules.orders.models import Order

log = get_logger()
UNTRACKED = "untracked:"
# cooking has started (the order reached the kitchen's first move): a hold is consumed, never released, from here
COOKING: frozenset[str] = frozenset(
    {OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED}
)


def hold_key(order: Order) -> str | None:
    """The key the order's hold was made under (the saga's / the bill's); None for neither (never for real orders)."""
    if order.channel == SalesChannel.POS and order.pos_bill_id is not None:
        return HOLD_KEY_POS.format(bill_id=order.pos_bill_id)
    if order.checkout_saga_id is not None:
        return HOLD_KEY_CHECKOUT.format(saga_id=order.checkout_saga_id)
    return None


@dataclass(frozen=True, slots=True)
class Taken:
    """What one batch gave to a movement: the batch, the quantity, the value that left (None: no cost known)."""

    batch: InventoryBatch
    qty: int
    value_paise: int | None


class Movements:
    """The writes shared by the port, the consumer and the admin service (the caller owns the transaction)."""

    def __init__(self, session: AsyncSession, path: str = "adjust") -> None:
        self.session = session
        self.path = path  # the bump reason / skipped-counter label (hold, release, adjust, wastage, ...)
        self._before: dict[uuid.UUID, dict[uuid.UUID, int]] = {}  # outlet -> item -> free, read under the locks

    async def lock(
        self, outlet_id: uuid.UUID, item_ids: Sequence[uuid.UUID], *, create: bool = False, track: bool = True
    ) -> dict[uuid.UUID, InventoryStock]:
        """
        The stock rows FOR UPDATE in item-id order (missing ones: created first when `create`). What is FREE is read
        afterwards, in its own statement (`free` / `short`): see the module docstring (8c-3a Part 0).
        `track` (8c-3b, MENU CROSSINGS): read the free quantities right after the lock (one statement), so
        `watch_levels` can tell whether the move crossed a menu threshold (stock_crossed) and bump the overlay. Hold
        paths pass False: `hold_check` judges and detects crossings in the statement they already run.
        """
        ids = sorted(set(item_ids), key=str)
        if not ids:
            return {}
        if create:
            await self.session.execute(
                insert(InventoryStock)
                .values([{"id": uuid7(), "outlet_id": outlet_id, "item_id": i} for i in ids])
                .on_conflict_do_nothing(index_elements=["outlet_id", "item_id"])
            )
        rows = await self.session.scalars(  # LOCK: the stock rows, item-id order (PERF: uq_inventory_stock_outlet_item)
            select(InventoryStock)
            .where(InventoryStock.outlet_id == outlet_id, InventoryStock.item_id.in_(ids))
            .order_by(InventoryStock.item_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        locked = {r.item_id: r for r in rows.all()}
        if track:
            seen = self._before.setdefault(outlet_id, {})
            new = [i for i in ids if i not in seen]
            if new:
                now = await free(self.session, outlet_id, new)
                seen.update({i: now.get(i, 0) for i in new})
        return locked

    def free_at_lock(self, outlet_id: uuid.UUID) -> dict[uuid.UUID, int]:
        """The free quantities read right after `lock(..., track=True)` (the same snapshot the old `free` read)."""
        return dict(self._before.get(outlet_id, {}))

    async def hold_check(self, outlet_id: uuid.UUID, deltas: Needs) -> None:
        """
        A HOLD change after `lock(..., track=False)`: ONE statement (stock_moves, under the locks) both refuses a net
        increase the free stock cannot cover (StockUnavailableError, nothing written yet) and finds the items whose
        free quantity crosses a menu threshold (before -> before - delta): those bump the outlet after commit.
        """
        short_items, crossed_items = await moves(self.session, outlet_id, deltas)
        if short_items:
            raise StockUnavailableError(f"not enough of {len(short_items)} ingredient(s)")
        if any(deltas.values()):
            self._crossings(outlet_id, crossed_items)

    def _crossings(self, outlet_id: uuid.UUID, items: Sequence[uuid.UUID]) -> None:
        """Over-bumping is allowed, under-bumping is a bug: ANY crossed item bumps the outlet (after commit)."""
        if items:
            request_bump(self.session, outlet_id, self.path)
        else:
            OVERLAY_BUMPS_SKIPPED.labels(path=self.path).inc()

    def bump_always(self, outlet_id: uuid.UUID, reason: str) -> None:
        """A move whose free-stock change is not tracked by deltas (cooking from an expired batch): bump anyway."""
        request_bump(self.session, outlet_id, reason)

    async def free(self, outlet_id: uuid.UUID, items: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
        """AFTER `lock`: each item's free quantity (stock_free_qty), its own statement (a new snapshot)."""
        return await free(self.session, outlet_id, items)

    def ledger(
        self,
        stock: InventoryStock,
        kind: LedgerKind,
        *,
        on_hand: int = 0,
        reserved: int = 0,
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None] = ("SYSTEM", None),
        batch_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> None:
        """Apply the deltas to the (locked) stock row and append the matching ledger row."""
        stock.on_hand += on_hand
        stock.reserved += reserved
        self.session.add(
            StockLedgerEntry(
                id=uuid7(),
                outlet_id=stock.outlet_id,
                item_id=stock.item_id,
                batch_id=batch_id,
                kind=kind.value,
                on_hand_delta=on_hand,
                reserved_delta=reserved,
                on_hand_after=stock.on_hand,
                reserved_after=stock.reserved,
                reference_type=ref[0],
                reference_id=ref[1],
                actor_type=actor[0],
                actor_id=actor[1],
                reason=reason,
            )
        )

    async def watch_levels(self, rows: Sequence[InventoryStock]) -> None:
        """StockLow ONCE per crossing below the reorder level; the flag resets when stock is back at / above it."""
        await self.session.flush()  # the versions the events carry
        events = []
        for stock in rows:
            available = stock.on_hand - stock.reserved
            if stock.reorder_level and available < stock.reorder_level and not stock.low_alerted:
                stock.low_alerted = True
                await self.session.flush()
                events.append(stock_low(stock))
            elif stock.low_alerted and available >= stock.reorder_level:
                stock.low_alerted = False
        await self.session.flush()  # the re-arm too: a caller's refresh() must not discard it
        # 8c-3b: the tracked moves' MENU crossings: free NOW (after every write of this move, still under the locks)
        # against free right after the lock
        for outlet_id, before in self._before.items():
            self._crossings(outlet_id, await crossed(self.session, outlet_id, before))
        self._before = {}
        if events:
            await write_outbox_events(self.session, events)
            log.info("inventory.stock_low", items=[str(e.payload["item_id"]) for e in events])

    async def rules(self, item_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, DeductionRule]:
        rows = await self.session.execute(
            select(InventoryItem.id, InventoryItem.deduction_rule).where(InventoryItem.id.in_(list(item_ids)))
        )
        return {i: DeductionRule(r) for i, r in rows.tuples()}

    async def take(
        self,
        stock: InventoryStock,
        qty: int,
        rule: DeductionRule,
        kind: LedgerKind,
        *,
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None],
        release_reserved: bool,
        reason: str | None = None,
        expired: ExpiredBatches = ExpiredBatches.BY_RULE,
    ) -> list[Taken]:
        """
        Take `qty` from the item's batches by its rule (stock row locked by the caller); one ledger row per batch.
        Returns what came from which batch (8b-2: wastage values it, a transfer carries it on).
        `expired` (8c-2, ADR 0037): BY_RULE (wastage / counts / adjust: what is binned), EXCLUDE (a transfer), or
        LAST_RESORT (cooking: usable batches only, expired ones solely for a hold that outlived its usable stock).
        """
        rows = await self.session.execute(  # PERF: ix_inventory_batches_open (partial: non-empty)
            select(InventoryBatch, batch_expired())
            .where(
                InventoryBatch.outlet_id == stock.outlet_id,
                InventoryBatch.item_id == stock.item_id,
                InventoryBatch.qty_remaining > 0,
            )
            .execution_options(populate_existing=True)
        )
        usable: list[InventoryBatch] = []
        stale: list[InventoryBatch] = []
        for batch, is_expired in rows.tuples():
            (stale if is_expired else usable).append(batch)
        strategy = STRATEGIES[rule]
        if expired == ExpiredBatches.BY_RULE:
            plan = strategy.plan(usable + stale, qty)
        elif expired == ExpiredBatches.EXCLUDE:
            plan = strategy.plan(usable, qty)
        else:
            plan = strategy.plan(usable, qty, last=stale)
            late = sum(part for batch, part in plan if batch in stale)
            if late:
                INVENTORY_EXPIRED_CONSUMED.inc(late)
                self.bump_always(stock.outlet_id, "expired_consumed")  # free stock ROSE by `late` (8c-3b)
                log.warning(
                    "inventory.expired_consumed", outlet_id=str(stock.outlet_id), item_id=str(stock.item_id), qty=late
                )
        taken = []
        for batch, part in plan:
            taken.append(
                self._take_from(stock, batch, part, kind, ref=ref, actor=actor, release=release_reserved, reason=reason)
            )
        return taken

    def take_batch(
        self,
        stock: InventoryStock,
        batch: InventoryBatch,
        qty: int,
        kind: LedgerKind,
        *,
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None],
        reason: str | None = None,
    ) -> Taken:
        """Take `qty` from ONE named batch (8b-2: throw away the expired one); stock row locked by the caller."""
        return self._take_from(stock, batch, qty, kind, ref=ref, actor=actor, release=False, reason=reason)

    def _take_from(
        self,
        stock: InventoryStock,
        batch: InventoryBatch,
        part: int,
        kind: LedgerKind,
        *,
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None],
        release: bool,
        reason: str | None,
    ) -> Taken:
        before = batch.qty_remaining
        batch.qty_remaining -= part  # ORM version CAS: a backstop (the stock row lock serialises batch writers)
        self.ledger(
            stock,
            kind,
            on_hand=-part,
            reserved=-part if release else 0,
            ref=ref,
            actor=actor,
            batch_id=batch.id,
            reason=reason,
        )
        # the value that left: the batch's worth before minus after (rounded values, so the books never drift)
        value = batch_value(before, batch.qty_received, batch.cost_paise)
        after = batch_value(batch.qty_remaining, batch.qty_received, batch.cost_paise)
        return Taken(batch, part, None if value is None or after is None else value - after)

    def give_back(
        self,
        stock: InventoryStock,
        batch: InventoryBatch,
        qty: int,
        kind: LedgerKind,
        *,
        ref: tuple[str, uuid.UUID],
        actor: tuple[str, uuid.UUID | None],
        reason: str | None = None,
    ) -> None:
        """Put `qty` back into the batch it came from (8b-2: a cancelled transfer); stock row locked by the caller."""
        batch.qty_remaining += qty  # CHECK qty_bounds: never above what the batch received
        self.ledger(stock, kind, on_hand=qty, ref=ref, actor=actor, batch_id=batch.id, reason=reason)

    def add_batch(
        self,
        stock: InventoryStock,
        qty: int,
        source: BatchSource,
        expires_on: date | None,
        *,
        cost_paise: int | None = None,
        received_at: datetime | None = None,
    ) -> InventoryBatch:
        """
        A new batch (stock row locked by the caller); `cost_paise` = what the WHOLE batch cost (a GRN line);
        `received_at` = keep the original arrival (a transfer: FIFO order carries on to the destination).
        """
        batch = InventoryBatch(
            id=uuid7(),
            outlet_id=stock.outlet_id,
            item_id=stock.item_id,
            source=source.value,
            qty_received=qty,
            qty_remaining=qty,
            expires_on=expires_on,
            cost_paise=cost_paise,
        )
        if received_at is not None:
            batch.received_at = received_at
        self.session.add(batch)
        return batch


class InventoryStockPort:
    """
    StockPort over Postgres inventory (see module docstring). Hold ids are the stock_holds row id, or
    `untracked:<key>` when nothing on the lines is tracked (no row: nothing to release).
    """

    # ------------------------------------------------------------------ reserve / release
    async def reserve(self, session: AsyncSession, key: str, outlet_id: uuid.UUID, lines: Sequence[StockLine]) -> str:
        needs = await ingredient_needs(session, lines)  # ONE statement; untracked lines -> nothing to hold
        if not needs:
            return f"{UNTRACKED}{key}"
        existing = await _hold_by_key(session, key)
        if existing is not None:
            return str(existing.id)  # a retried step: the same hold, nothing held twice
        m = Movements(session, "hold")
        rows = await m.lock(outlet_id, list(needs), track=False)  # LOCK: stock rows, item-id order
        existing = await _hold_by_key(session, key)  # a duplicate that waited on the locks finds the winner's hold
        if existing is not None:
            return str(existing.id)
        await m.hold_check(outlet_id, needs)  # free + short + menu crossings: ONE statement after the locks
        hold = StockHold(id=uuid7(), key=key, outlet_id=outlet_id, status=HoldStatus.HELD.value)
        session.add(hold)
        await session.flush()
        session.add_all([StockHoldLine(hold_id=hold.id, item_id=i, qty=q) for i, q in needs.items()])
        for item_id, qty in needs.items():
            m.ledger(rows[item_id], LedgerKind.HOLD, reserved=qty, ref=("stock_hold", hold.id))
        await m.watch_levels(list(rows.values()))
        return str(hold.id)

    async def release(self, session: AsyncSession, hold_id: str) -> None:
        if hold_id.startswith(UNTRACKED):
            return
        hold = await _lock_hold(session, select(StockHold).where(StockHold.id == uuid.UUID(hold_id)))
        if hold is not None and hold.status == HoldStatus.HELD:
            await _set_hold(session, hold, {})

    # ------------------------------------------------------------------ an order's lines change (5c / closing)
    async def replace(
        self, session: AsyncSession, order_id: uuid.UUID, old: Sequence[StockLine], new: Sequence[StockLine]
    ) -> None:
        """
        The order's hold follows its new lines (empty = cancel / reject / void: released). A CONSUMED hold is left
        alone (the food was cooked: nothing comes back). An order without a hold (placed before Phase 8, or nothing
        tracked) gets one if its new lines need stock.
        """
        order = await session.get(Order, order_id)
        key = hold_key(order) if order is not None else None
        if order is None or key is None:
            return
        hold = await _lock_hold(session, select(StockHold).where(StockHold.key == key))  # LOCK: the hold (first)
        if hold is not None and hold.status == HoldStatus.CONSUMED:
            log.info("inventory.replace_after_consume", order_id=str(order_id), lines=len(new))
            return
        if not new and hold is not None and hold.status == HoldStatus.HELD and order.status in COOKING:
            # cancelled / voided after cooking started, before the consumer got to it: the food was made -> consume
            await self._consume_locked(session, hold, order)
            return
        needs = await ingredient_needs(session, new)
        if hold is None:
            if needs:
                await self.reserve(session, key, order.outlet_id, new)
            return
        await _set_hold(session, hold, needs)

    async def replace_shortage(
        self, session: AsyncSession, order_id: uuid.UUID, new: Sequence[StockLine]
    ) -> list[uuid.UUID]:
        """
        Read-only twin of `replace` (8c-3b, the modify preview): the SAME branches (no hold key / CONSUMED / cooked
        -> nothing judged; no hold -> the whole need; a hold -> the NET per-ingredient increase over what it holds:
        `net_increases`), judged by the SAME shared rule (stock_shortage). No locks: a preview can be overtaken by
        other sales; modify re-checks under the stock row locks.
        """
        order = await session.get(Order, order_id)
        key = hold_key(order) if order is not None else None
        if order is None or key is None:
            return []
        needs = await ingredient_needs(session, new)
        if not needs:  # nothing tracked in the new lines: no increase can be short (whatever the hold holds)
            return []
        hold = await _hold_by_key(session, key)
        if hold is not None and hold.status == HoldStatus.CONSUMED:
            return []
        current = await _hold_lines(session, hold.id) if hold is not None and hold.status == HoldStatus.HELD else {}
        outlet_id = hold.outlet_id if hold is not None else order.outlet_id
        return [item for item, _, _ in await shortage(session, outlet_id, net_increases(current, needs))]

    # ------------------------------------------------------------------ cooking started (the consumer)
    async def consume(self, session: AsyncSession, order: Order) -> StockHold | None:
        """HELD -> CONSUMED: each line taken from the batches by the item's rule. Anything else: None (no-op)."""
        key = hold_key(order)
        if key is None:
            return None
        hold = await _lock_hold(session, select(StockHold).where(StockHold.key == key))  # LOCK: the hold (first)
        if hold is None or hold.status != HoldStatus.HELD:
            return None
        await self._consume_locked(session, hold, order)
        return hold

    async def _consume_locked(self, session: AsyncSession, hold: StockHold, order: Order) -> None:
        lines = await _hold_lines(session, hold.id)
        # cooking takes on_hand AND reserved alike: free stock does not move (no crossing), except when an expired
        # batch is used (take() bumps then): no tracking statement on this path
        m = Movements(session, "consume")
        rows = await m.lock(hold.outlet_id, list(lines), track=False)  # LOCK: stock rows, item-id order
        rules = await m.rules(list(lines))
        for item_id in sorted(lines, key=str):
            await m.take(
                rows[item_id],
                lines[item_id],
                rules[item_id],
                LedgerKind.CONSUME,
                ref=("stock_hold", hold.id),
                actor=("SYSTEM", None),
                release_reserved=True,
                expired=ExpiredBatches.LAST_RESORT,  # a sale never takes expired stock while usable stock is left
            )
        hold.status = HoldStatus.CONSUMED.value
        hold.order_id = order.id
        await session.flush()
        log.info("inventory.consumed", order_id=str(order.id), hold_id=str(hold.id), items=len(lines))


def net_increases(current: Needs, target: Needs) -> Needs:
    """
    THE rule for a hold that changes (modify / replace): per INGREDIENT, summed over every line, what the hold must
    take beyond what it already holds. Only increases are judged: an ingredient whose need does not grow is never
    refused, however low its stock (the order already holds it), and two lines sharing an ingredient are judged on
    their SUM.
    """
    return {
        i: target.get(i, 0) - current.get(i, 0)
        for i in set(current) | set(target)
        if target.get(i, 0) > current.get(i, 0)
    }


async def lock_menu_inputs(
    session: AsyncSession,
    *,
    variant_ids: Sequence[uuid.UUID] = (),
    item_ids: Sequence[uuid.UUID] = (),
    bump: str | None = None,
) -> None:
    """
    8c-3b: a change of what dishes NEED (a recipe, a combo's components) changes the menu thresholds. Without care a
    concurrent stock move could judge its crossings on the OLD thresholds, commit after this change's bump, and leave
    a cached overlay stale. So this locks the stock rows of every ingredient involved (the variants' CURRENT recipes
    + the new items), at EVERY outlet, in (item, outlet) order: consistent with the movers' item order within one
    outlet (no deadlock). A mover holding them commits first (this change's bump follows); a mover that waited reads
    the NEW recipe (its crossing statement starts after the lock). `bump`: also bump every outlet after commit
    (recipe edits; a combo edit already bumps the catalog version, part of the overlay key).
    """
    items = set(item_ids)
    if variant_ids:
        items |= set(
            (
                await session.scalars(select(RecipeLine.item_id).where(RecipeLine.variant_id.in_(list(variant_ids))))
            ).all()
        )
    if items:
        await session.execute(  # LOCK: every outlet's stock rows of these ingredients, (item, outlet) order
            select(InventoryStock.id)
            .where(InventoryStock.item_id.in_(sorted(items, key=str)))
            .order_by(InventoryStock.item_id, InventoryStock.outlet_id)
            .with_for_update()
        )
    if bump is not None:
        request_bump_all(session, bump)


async def _hold_by_key(session: AsyncSession, key: str) -> StockHold | None:
    hold: StockHold | None = await session.scalar(select(StockHold).where(StockHold.key == key))  # uq_stock_holds_key
    return hold


async def _lock_hold(session: AsyncSession, stmt: object) -> StockHold | None:
    hold: StockHold | None = await session.scalar(
        stmt.with_for_update().execution_options(populate_existing=True)  # type: ignore[attr-defined]
    )
    return hold


async def _hold_lines(session: AsyncSession, hold_id: uuid.UUID) -> dict[uuid.UUID, int]:
    rows = await session.execute(
        select(StockHoldLine.item_id, StockHoldLine.qty).where(StockHoldLine.hold_id == hold_id)
    )
    return dict(rows.tuples().all())


async def _set_hold(session: AsyncSession, hold: StockHold, target: Needs) -> None:
    """The (locked) hold now holds `target` (empty: RELEASED); increases need the stock to be available."""
    current = await _hold_lines(session, hold.id) if hold.status == HoldStatus.HELD else {}
    items = set(current) | set(target)
    deltas = {i: target.get(i, 0) - current.get(i, 0) for i in items}
    m = Movements(session, "hold" if any(d > 0 for d in deltas.values()) else "release")
    rows = await m.lock(hold.outlet_id, list(items), track=False)  # LOCK: stock rows, item-id order (after the hold)
    # ONE statement: the NET per-ingredient increases judged (net_increases' rule: only deltas > 0 can be short) and
    # the menu crossings of every change, releases included (a release can un-sell a dish)
    await m.hold_check(hold.outlet_id, deltas)
    for item_id in sorted(items, key=str):
        delta = target.get(item_id, 0) - current.get(item_id, 0)
        if delta:
            kind = LedgerKind.HOLD if delta > 0 else LedgerKind.RELEASE
            m.ledger(rows[item_id], kind, reserved=delta, ref=("stock_hold", hold.id))
    await session.execute(delete(StockHoldLine).where(StockHoldLine.hold_id == hold.id))
    session.add_all([StockHoldLine(hold_id=hold.id, item_id=i, qty=q) for i, q in target.items()])
    hold.status = (HoldStatus.HELD if target else HoldStatus.RELEASED).value
    await m.watch_levels(list(rows.values()))
