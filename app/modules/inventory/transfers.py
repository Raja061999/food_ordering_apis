"""
PURPOSE:    Stock transfers between outlets (Phase 8b-2, ADR 0035): the source DISPATCHES (its stock leaves by each
            item's rule; each source batch's part keeps its use-by date, original arrival and cost share), the
            transfer is IN_TRANSIT, then the destination RECEIVES (new batches carrying those on; a shortfall is a
            TRANSIT_LOSS wastage entry at the source) or the source CANCELS (back into its original batches). Each
            step is ONE transaction with its ledger rows, StockLow, an outbox event and the audit row.
LAYER:      modules / inventory (application)
DEPENDS ON: inventory (models, stock.Movements, valuation, events, errors), checkout.idempotency (key rules), audit
USED BY:    inventory.router_admin

RULES:
  - who: `inventory:transfer` at the SOURCE to dispatch / cancel, at the DESTINATION to receive; reads
    `inventory:read` at either outlet (another outlet's transfer is 404);
  - dispatch: two different outlets, active ingredients once each, never below what open orders hold at the source
    (409 STOCK_BELOW_RESERVED); Idempotency-Key required (same key + body -> the same transfer, `replayed`);
  - receive: per item at most what was sent (omitted items arrive in full); the shortfall is valued at cost;
  - value is conserved: what left the source = what reached the destination + the transit loss (cost shares split
    with rounded values, so no paisa appears or disappears).
CONCURRENCY (CONCURRENCY.md): every step takes ONE outlet's stock rows (item-id order); receive / cancel lock the
             transfer row FIRST, so a receive racing a cancel serialises on it and exactly one wins. A dispatch
             re-checks its key under the stock row locks (a duplicate that waited replays the winner's transfer);
             uq_stock_transfers_from_key is the backstop.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import orjson
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.static_data.inventory import (
    MAX_TRANSFER_LINES,
    TRANSFER_TRANSITIONS,
    BatchSource,
    DeductionRule,
    ExpiredBatches,
    LedgerKind,
    TransferStatus,
    WasteReason,
)
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.messaging.outbox import OutboxMessage, write_outbox_events
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.checkout.idempotency import KEY_MAX, KEY_MIN, IdempotencyKeyReusedError
from app.modules.inventory.errors import (
    InvalidTransferTransitionError,
    StaleTransferError,
    StockBelowReservedError,
    TransferInvalidError,
)
from app.modules.inventory.events import transfer_event, wastage_recorded
from app.modules.inventory.models import (
    InventoryBatch,
    InventoryItem,
    InventoryStock,
    StockTransfer,
    StockTransferLine,
    StockTransferPortion,
    WastageEntry,
)
from app.modules.inventory.schemas import MAX_QTY
from app.modules.inventory.stock import Movements
from app.modules.inventory.valuation import batch_value
from app.modules.outlets.models import Outlet

log = get_logger()
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def body_hash(body: dict[str, Any]) -> str:
    """sha256 of the canonical request (sorted keys): key order or whitespace never makes a "different" body."""
    return hashlib.sha256(orjson.dumps({"scope": "transfer", "body": body}, option=orjson.OPT_SORT_KEYS)).hexdigest()


def split(portions: Sequence[StockTransferPortion], received: int) -> list[int]:
    """
    How much of each portion arrived, the earliest use-by date first (undated last, then oldest arrival): what is
    short is the stock that would have gone last anyway. Pure.
    """
    order = sorted(
        range(len(portions)),
        key=lambda i: (
            portions[i].expires_on is None,
            portions[i].expires_on or date.max,
            portions[i].batch_received_at,
            str(portions[i].id),
        ),
    )
    got = [0] * len(portions)
    left = received
    for i in order:
        got[i] = min(portions[i].qty, left)
        left -= got[i]
    return got


class _ReplayUnderLock(Exception):  # noqa: N818 - control flow, never leaves this module
    def __init__(self, transfer_id: uuid.UUID | None) -> None:
        self.transfer_id = transfer_id  # None: the key was taken meanwhile (look it up after the rollback)


@dataclass(frozen=True, slots=True)
class Dispatched:
    transfer: StockTransfer
    replayed: bool


class TransferLifecycle:
    """
    PATTERN:      State machine (table-driven), like PoLifecycle: TRANSFER_TRANSITIONS (static_data.inventory) lists
                  the legal moves; `move()` is the only status change; `locked()` the first lock of every step.
    WHY:          a transfer is acted on by two outlets at different times (receive at one, cancel at the other); one
                  table + one guard under the transfer's row lock means a received transfer can never be cancelled (its
                  goods would exist twice) and a cancelled one never received. Not a saga: both steps are local
                  transactions in one database, and the "undo" (cancel) is a person's decision, not an automatic
                  compensation (ADR 0035, D3).
    HOW TO EXTEND: a new status (e.g. PICKED_UP for a driver) = a TransferStatus member, its TRANSFER_TRANSITIONS row,
                  the CHECK on stock_transfers.status (a migration) and the step that moves into it via `move()`.
    USED BY:      TransferService.receive / cancel.
    """

    def __init__(self, session: Any) -> None:
        self.session = session

    async def locked(self, transfer_id: uuid.UUID, version: int | None) -> StockTransfer:
        row: StockTransfer | None = await self.session.scalar(
            select(StockTransfer)
            .where(StockTransfer.id == transfer_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise NotFoundError("Transfer not found")
        if version is not None and row.version != version:
            raise StaleTransferError(f"The transfer is at version {row.version}; reload it and retry.")
        return row

    @staticmethod
    def move(transfer: StockTransfer, to: TransferStatus) -> None:
        current = TransferStatus(transfer.status)
        if to not in TRANSFER_TRANSITIONS[current]:
            raise InvalidTransferTransitionError(f"A {current} transfer cannot become {to}.")
        transfer.status = to.value


class TransferService:
    """Dispatch, receive, cancel and read transfers (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor
        self.lifecycle = TransferLifecycle(uow.session)

    async def _snap(self, transfer_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(StockTransfer, transfer_id, populate_existing=True)
        if row is None:
            return None
        return {
            "status": row.status,
            "from": str(row.from_outlet_id),
            "to": str(row.to_outlet_id),
            "value_paise": row.value_paise,
            "received_value_paise": row.received_value_paise,
        }

    # ------------------------------------------------------------------ reads
    async def transfers(
        self, outlet_id: uuid.UUID, *, direction: str, before: uuid.UUID | None, limit: int
    ) -> list[StockTransfer]:
        """Newest first. PERF: ix_stock_transfers_from / ix_stock_transfers_to (a BitmapOr for "all")."""
        side = {
            "out": StockTransfer.from_outlet_id == outlet_id,
            "in": StockTransfer.to_outlet_id == outlet_id,
        }.get(direction, or_(StockTransfer.from_outlet_id == outlet_id, StockTransfer.to_outlet_id == outlet_id))
        stmt = select(StockTransfer).where(side)
        if before is not None:
            stmt = stmt.where(StockTransfer.id < before)
        return list((await self.uow.session.scalars(stmt.order_by(StockTransfer.id.desc()).limit(limit))).all())

    async def transfer(
        self, outlet_id: uuid.UUID, transfer_id: uuid.UUID
    ) -> tuple[StockTransfer, list[tuple[StockTransferLine, InventoryItem]], list[StockTransferPortion]]:
        row = await self.uow.session.get(StockTransfer, transfer_id, populate_existing=True)
        if row is None or outlet_id not in (row.from_outlet_id, row.to_outlet_id):
            raise NotFoundError("Transfer not found")
        lines = await self.uow.session.execute(  # PERF: uq_stock_transfer_lines_transfer_item (prefix)
            select(StockTransferLine, InventoryItem)
            .join(InventoryItem, InventoryItem.id == StockTransferLine.item_id)
            .where(StockTransferLine.transfer_id == transfer_id)
            .order_by(InventoryItem.code)
            .execution_options(populate_existing=True)
        )
        pairs = [(ln, i) for ln, i in lines.tuples()]
        portions = await self._portions([ln.id for ln, _ in pairs])
        return row, pairs, portions

    async def _portions(self, line_ids: Sequence[uuid.UUID]) -> list[StockTransferPortion]:
        rows = await self.uow.session.scalars(  # PERF: ix_stock_transfer_portions_line
            select(StockTransferPortion)
            .where(StockTransferPortion.line_id.in_(list(line_ids)))
            .order_by(StockTransferPortion.id)
            .execution_options(populate_existing=True)
        )
        return list(rows.all())

    # ------------------------------------------------------------------ dispatch
    async def _by_key(self, from_outlet: uuid.UUID, key: str, digest: str) -> StockTransfer | None:
        row: StockTransfer | None = await self.uow.session.scalar(  # PERF: uq_stock_transfers_from_key
            select(StockTransfer).where(
                StockTransfer.from_outlet_id == from_outlet, StockTransfer.idempotency_key == key
            )
        )
        if row is not None and row.request_hash != digest:
            raise IdempotencyKeyReusedError()
        return row

    async def dispatch(
        self,
        *,
        from_outlet: uuid.UUID,
        to_outlet: uuid.UUID,
        lines: Sequence[tuple[uuid.UUID, int]],
        note: str | None,
        key: str,
        body: dict[str, Any],
    ) -> Dispatched:
        if not (KEY_MIN <= len(key) <= KEY_MAX and KEY_PATTERN.match(key)):
            raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
        digest = body_hash(body)
        done = await self._by_key(from_outlet, key, digest)  # STEP 0: a completed key answers without any lock
        if done is None:
            try:
                created = await self._dispatch(
                    transfer_id=uuid7(),
                    from_outlet=from_outlet,
                    to_outlet=to_outlet,
                    lines=lines,
                    note=note,
                    key=key,
                    digest=digest,
                )
                return Dispatched(created, replayed=False)
            except _ReplayUnderLock:
                await self.uow.rollback()  # nothing of ours was written (no audit row: nothing happened)
                done = await self._by_key(from_outlet, key, digest)
                assert done is not None  # noqa: S101 - committed by the winner
        log.info("inventory.transfer_replayed", transfer_id=str(done.id))
        return Dispatched(done, replayed=True)

    async def _check_dispatch(
        self, from_outlet: uuid.UUID, to_outlet: uuid.UUID, lines: Sequence[tuple[uuid.UUID, int]]
    ) -> dict[uuid.UUID, InventoryItem]:
        if from_outlet == to_outlet:
            raise TransferInvalidError("A transfer goes to ANOTHER outlet.")
        outlets = (
            await self.uow.session.scalars(
                select(Outlet.id).where(Outlet.id.in_([from_outlet, to_outlet]), Outlet.deleted_at.is_(None))
            )
        ).all()
        if len(outlets) != 2:
            raise TransferInvalidError("Unknown outlet.")
        ids = [i for i, _ in lines]
        if not lines or len(lines) > MAX_TRANSFER_LINES or len(set(ids)) != len(ids):
            raise TransferInvalidError(f"1 to {MAX_TRANSFER_LINES} ingredients, each once.")
        if any(not 0 < q <= MAX_QTY for _, q in lines):
            raise TransferInvalidError(f"Each quantity is 1 to {MAX_QTY} base units.")
        items = (
            await self.uow.session.scalars(
                select(InventoryItem).where(InventoryItem.id.in_(ids), InventoryItem.is_active)
            )
        ).all()
        if len(items) != len(ids):
            raise TransferInvalidError("Unknown or inactive ingredient.")
        return {i.id: i for i in items}

    @audit_log("inventory.transfer.dispatch", entity="stock_transfer", entity_arg="transfer_id", snapshot="_snap")
    async def _dispatch(
        self,
        *,
        transfer_id: uuid.UUID,
        from_outlet: uuid.UUID,
        to_outlet: uuid.UUID,
        lines: Sequence[tuple[uuid.UUID, int]],
        note: str | None,
        key: str,
        digest: str,
    ) -> StockTransfer:
        session = self.uow.session
        items = await self._check_dispatch(from_outlet, to_outlet, lines)
        m = Movements(session, "transfer")
        stock = await m.lock(from_outlet, [i for i, _ in lines])  # LOCK: the source's stock rows, item-id order
        # FIRST the key: a duplicate that waited on the locks must replay the winner's transfer, not find the stock
        # the winner just took and answer "not enough"
        winner = await self._by_key(from_outlet, key, digest)
        if winner is not None:
            raise _ReplayUnderLock(winner.id)
        # 8c-2: only USABLE stock travels (expired batches stay to be written off at the source); free is read after
        # the lock (8c-3a Part 0), by the shared rule
        free = m.free_at_lock(from_outlet)  # read right after the lock (8c-3b tracking): no second statement
        short = [i for i, q in lines if i not in stock or free.get(i, 0) < q]
        if short:
            raise StockBelowReservedError(
                f"{len(short)} ingredient(s) do not have that much usable stock free at the source (open orders hold"
                " the rest, expired stock does not travel)."
            )
        ref, actor = ("stock_transfer", transfer_id), ("ADMIN", self.actor.subject_id)
        planned: list[tuple[StockTransferLine, list[StockTransferPortion]]] = []
        total = 0
        for item_id, qty in sorted(lines, key=lambda x: str(x[0])):
            taken = await m.take(
                stock[item_id],
                qty,
                DeductionRule(items[item_id].deduction_rule),
                LedgerKind.TRANSFER_OUT,
                ref=ref,
                actor=actor,
                release_reserved=False,
                expired=ExpiredBatches.EXCLUDE,
            )
            line = StockTransferLine(id=uuid7(), transfer_id=transfer_id, item_id=item_id, qty_sent=qty)
            portions = [
                StockTransferPortion(
                    id=uuid7(),
                    line_id=line.id,
                    source_batch_id=t.batch.id,
                    qty=t.qty,
                    expires_on=t.batch.expires_on,
                    batch_received_at=t.batch.received_at,
                    cost_paise=t.value_paise,
                )
                for t in taken
            ]
            total += sum(p.cost_paise or 0 for p in portions)
            planned.append((line, portions))
        transfer = StockTransfer(
            id=transfer_id,
            from_outlet_id=from_outlet,
            to_outlet_id=to_outlet,
            status=TransferStatus.IN_TRANSIT.value,
            idempotency_key=key,
            request_hash=digest,
            note=note,
            value_paise=total,
            dispatched_by=self.actor.subject_id,
        )
        await session.flush()  # the batches and ledger rows (outside the savepoint below)
        try:
            async with session.begin_nested():
                session.add(transfer)
                await session.flush()  # uq_stock_transfers_from_key: the same key with OTHER items, at once
        except IntegrityError:
            raise _ReplayUnderLock(None) from None
        session.add_all([ln for ln, _ in planned])
        await session.flush()
        session.add_all([p for _, ps in planned for p in ps])
        await session.flush()
        await m.watch_levels(list(stock.values()))
        sent = {str(ln.item_id): (ln.qty_sent, None) for ln, _ in planned}
        await write_outbox_events(session, [transfer_event("dispatch", transfer, sent)])
        log.info("inventory.transfer_dispatched", transfer_id=str(transfer_id), lines=len(planned))
        return transfer

    # ------------------------------------------------------------------ receive
    @audit_log("inventory.transfer.receive", entity="stock_transfer", entity_arg="transfer_id", snapshot="_snap")
    async def receive(
        self,
        *,
        outlet_id: uuid.UUID,
        transfer_id: uuid.UUID,
        version: int,
        received: Mapping[uuid.UUID, int],
    ) -> StockTransfer:
        """At the destination. `received`: item -> what arrived (an item left out arrived in full)."""
        session = self.uow.session
        transfer = await self.lifecycle.locked(transfer_id, version)  # LOCK 1: the transfer
        if transfer.to_outlet_id != outlet_id:
            raise NotFoundError("Transfer not found")
        self.lifecycle.move(transfer, TransferStatus.RECEIVED)
        # with the status, never after it: any flush in between must already satisfy CHECK received_has_receiver
        transfer.received_by = self.actor.subject_id
        transfer.received_at = func.now()
        lines = list(
            (
                await session.scalars(
                    select(StockTransferLine)
                    .where(StockTransferLine.transfer_id == transfer.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        by_item = {ln.item_id: ln for ln in lines}
        unknown = set(received) - set(by_item)
        if unknown or any(not 0 <= q <= by_item[i].qty_sent for i, q in received.items() if i in by_item):
            raise TransferInvalidError("Received: items on this transfer only, 0 up to what was sent.")
        portions = await self._portions([ln.id for ln in lines])
        of_line: dict[uuid.UUID, list[StockTransferPortion]] = {}
        for p in portions:
            of_line.setdefault(p.line_id, []).append(p)
        m = Movements(session, "transfer")
        stock = await m.lock(outlet_id, list(by_item), create=True)  # LOCK 2: the destination's stock rows
        ref, actor = ("stock_transfer", transfer.id), ("ADMIN", self.actor.subject_id)
        arrived_value, losses = 0, []
        placed: list[tuple[StockTransferPortion, int, uuid.UUID | None]] = []
        for line in sorted(lines, key=lambda ln: str(ln.item_id)):
            arrival = _arrive(
                m, stock[line.item_id], of_line[line.id], received.get(line.item_id, line.qty_sent), ref, actor
            )
            arrived_value += arrival.value_paise
            placed += arrival.placed
            line.qty_received = arrival.qty
            if line.qty_received < line.qty_sent:
                losses.append(
                    WastageEntry(  # charged to the SOURCE: the goods left its books and never reached ours
                        id=uuid7(),
                        outlet_id=transfer.from_outlet_id,
                        item_id=line.item_id,
                        qty=line.qty_sent - line.qty_received,
                        reason=WasteReason.TRANSIT_LOSS.value,
                        value_paise=arrival.lost_value_paise,
                        unvalued_qty=arrival.unvalued_lost,
                        transfer_id=transfer.id,
                        actor_id=self.actor.subject_id,
                    )
                )
        await session.flush()  # the new batches (FK targets of the portions' dest_batch_id)
        for p, g, batch_id in placed:
            p.qty_received = g
            p.dest_batch_id = batch_id
        session.add_all(losses)
        transfer.received_value_paise = arrived_value
        await session.flush()
        await m.watch_levels(list(stock.values()))
        await session.refresh(transfer)
        lines_out: dict[str, tuple[int, int | None]] = {str(ln.item_id): (ln.qty_sent, ln.qty_received) for ln in lines}
        events: list[OutboxMessage] = [transfer_event("receive", transfer, lines_out)]
        events += [wastage_recorded(e) for e in losses]
        await write_outbox_events(session, events)
        log.info("inventory.transfer_received", transfer_id=str(transfer.id), short_lines=len(losses))
        return transfer

    # ------------------------------------------------------------------ cancel
    @audit_log("inventory.transfer.cancel", entity="stock_transfer", entity_arg="transfer_id", snapshot="_snap")
    async def cancel(self, *, outlet_id: uuid.UUID, transfer_id: uuid.UUID, version: int, reason: str) -> StockTransfer:
        """At the source, while IN_TRANSIT: every portion goes back into the batch it came from."""
        session = self.uow.session
        transfer = await self.lifecycle.locked(transfer_id, version)  # LOCK 1: the transfer
        if transfer.from_outlet_id != outlet_id:
            raise NotFoundError("Transfer not found")
        self.lifecycle.move(transfer, TransferStatus.CANCELLED)
        transfer.cancelled_by = self.actor.subject_id  # with the status (CHECK cancelled_has_canceller)
        transfer.cancel_reason = reason
        lines = list(
            (await session.scalars(select(StockTransferLine).where(StockTransferLine.transfer_id == transfer.id))).all()
        )
        item_of = {ln.id: ln.item_id for ln in lines}
        portions = await self._portions(list(item_of))
        m = Movements(session, "transfer")
        stock = await m.lock(outlet_id, list(item_of.values()))  # LOCK 2: the source's stock rows
        batches = {
            b.id: b
            for b in (
                await session.scalars(
                    select(InventoryBatch)
                    .where(InventoryBatch.id.in_([p.source_batch_id for p in portions]))
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        ref, actor = ("stock_transfer", transfer.id), ("ADMIN", self.actor.subject_id)
        for p in sorted(portions, key=lambda x: (str(item_of[x.line_id]), str(x.id))):
            m.give_back(
                stock[item_of[p.line_id]],
                batches[p.source_batch_id],
                p.qty,
                LedgerKind.TRANSFER_IN,
                ref=ref,
                actor=actor,
                reason="transfer cancelled",
            )
        await session.flush()
        await m.watch_levels(list(stock.values()))
        await session.refresh(transfer)
        lines_out: dict[str, tuple[int, int | None]] = {str(ln.item_id): (ln.qty_sent, 0) for ln in lines}
        await write_outbox_events(session, [transfer_event("cancel", transfer, lines_out)])
        log.info("inventory.transfer_cancelled", transfer_id=str(transfer.id))
        return transfer


@dataclass(frozen=True, slots=True)
class Arrival:
    """One line at the destination: what arrived (qty, value), what was lost (value, uncosted qty), per portion."""

    qty: int
    value_paise: int
    lost_value_paise: int
    unvalued_lost: int
    placed: list[tuple[StockTransferPortion, int, uuid.UUID | None]]


def _arrive(
    m: Movements,
    stock: InventoryStock,
    portions: Sequence[StockTransferPortion],
    qty: int,
    ref: tuple[str, uuid.UUID],
    actor: tuple[str, uuid.UUID | None],
) -> Arrival:
    """New destination batches for what arrived of one line (the destination's stock row is locked by the caller)."""
    got = split(portions, qty)
    value = lost = unvalued = 0
    placed: list[tuple[StockTransferPortion, int, uuid.UUID | None]] = []
    for p, g in zip(portions, got, strict=True):
        cost_got = batch_value(g, p.qty, p.cost_paise)  # the cost share that arrived (rounded once)
        if p.cost_paise is None or cost_got is None:
            unvalued += p.qty - g
        else:
            value += cost_got
            lost += p.cost_paise - cost_got
        if not g:
            placed.append((p, 0, None))
            continue
        batch = m.add_batch(
            stock, g, BatchSource.TRANSFER_IN, p.expires_on, cost_paise=cost_got, received_at=p.batch_received_at
        )
        m.ledger(stock, LedgerKind.TRANSFER_IN, on_hand=g, ref=ref, actor=actor, batch_id=batch.id, reason="received")
        placed.append((p, g, batch.id))
    return Arrival(sum(got), value, lost, unvalued, placed)
