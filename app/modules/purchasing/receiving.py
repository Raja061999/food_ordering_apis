"""
PURPOSE:    Goods received against a purchase order (GRN, Phase 8b-1, ADR 0034): each delivered line becomes ONE new
            batch at the outlet (its cost, expiry, supplier batch code), ONE GRN ledger row, and moves the order to
            PARTIALLY_RECEIVED / RECEIVED. One transaction: the receipt, batches, ledger, order, the supplier's last
            price, StockLow re-arm, GoodsReceived (outbox) and the audit row commit together.
LAYER:      modules / purchasing (application)
DEPENDS ON: purchasing (models, orders.PoLifecycle, events, errors), inventory (stock.Movements, models), audit
USED BY:    purchasing.router_admin

RULES:
  - only an APPROVED / PARTIALLY_RECEIVED order takes goods (409 INVALID_STATE_TRANSITION);
  - never above what a line still has outstanding (409 GRN_OVER_RECEIPT): packs_received <= packs_ordered is also a
    DB CHECK;
  - an item deducted FEFO needs its use-by date; goods already past it (outlet's local date) are refused (422
    GRN_INVALID);
  - the price actually charged may differ from the order's: both are kept (the variance), the batch is costed at
    the actual price;
  - Idempotency-Key (required): the same key + the same body -> the same receipt (replayed, nothing received
    twice); the same key + another body -> 409 IDEMPOTENCY_KEY_REUSED.
CONCURRENCY (CONCURRENCY.md):
  - lock order: the ORDER row first (FOR UPDATE), then the stock rows in item-id order (Movements.lock), the same
    order every stock writer uses after its own first lock; no writer takes a stock row then an order: no cycle.
  - two deliveries against one order serialise on the order row: outstanding is read under it (never over-received).
  - a duplicate submit that waited on the lock re-checks the key UNDER it and replays the winner's receipt.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import orjson
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.common.ids import uuid7
from app.common.static_data.inventory import BatchSource, DeductionRule, LedgerKind
from app.common.static_data.purchasing import RECEIVABLE_PO_STATUSES, PoStatus
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.messaging.outbox import write_outbox_events
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.checkout.idempotency import KEY_MAX, KEY_MIN, IdempotencyKeyReusedError
from app.modules.inventory.expiry import local_today
from app.modules.inventory.models import InventoryItem
from app.modules.inventory.stock import Movements
from app.modules.purchasing.errors import GrnInvalidError, GrnOverReceiptError, InvalidPoTransitionError
from app.modules.purchasing.events import goods_received
from app.modules.purchasing.models import GoodsReceipt, GoodsReceiptLine, PurchaseOrder, PurchaseOrderLine, SupplierItem
from app.modules.purchasing.orders import PoLifecycle

log = get_logger()
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True, slots=True)
class ReceiveLine:
    """`packs` delivered against the order line; price defaults to the order's."""

    po_line_id: uuid.UUID
    packs: int
    price_per_pack_paise: int | None
    expires_on: date | None
    supplier_batch_code: str | None


@dataclass(frozen=True, slots=True)
class Received:
    receipt: GoodsReceipt
    lines: list[GoodsReceiptLine]
    replayed: bool


def body_hash(body: dict[str, Any]) -> str:
    """sha256 of the canonical request (sorted keys): key order or whitespace never makes a "different" body."""
    return hashlib.sha256(orjson.dumps({"scope": "grn", "body": body}, option=orjson.OPT_SORT_KEYS)).hexdigest()


class _ReplayUnderLock(Exception):  # noqa: N818 - control flow, never leaves this module
    """A duplicate that waited on the order's lock found the winner's receipt: answer from it, write nothing."""

    def __init__(self, receipt_id: uuid.UUID) -> None:
        self.receipt_id = receipt_id


class ReceivingService:
    """Receive goods against a purchase order (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snap(self, *, po_id: uuid.UUID, **_: Any) -> dict[str, Any] | None:
        po = await self.uow.session.get(PurchaseOrder, po_id, populate_existing=True)
        if po is None:
            return None
        rows = await self.uow.session.execute(
            select(PurchaseOrderLine.item_id, PurchaseOrderLine.packs_received).where(
                PurchaseOrderLine.purchase_order_id == po_id
            )
        )
        return {
            "status": po.status,
            "received_paise": po.received_paise,
            "received": sorted([str(i), r] for i, r in rows.tuples()),
        }

    async def _lines_of(self, receipt_id: uuid.UUID) -> list[GoodsReceiptLine]:
        rows = await self.uow.session.scalars(  # PERF: ix_goods_receipt_lines_receipt
            select(GoodsReceiptLine).where(GoodsReceiptLine.receipt_id == receipt_id).order_by(GoodsReceiptLine.id)
        )
        return list(rows.all())

    async def _by_key(self, po_id: uuid.UUID, key: str, digest: str) -> GoodsReceipt | None:
        """PERF: uq_goods_receipts_po_key. The same key with another body -> 409 IDEMPOTENCY_KEY_REUSED."""
        row: GoodsReceipt | None = await self.uow.session.scalar(
            select(GoodsReceipt).where(GoodsReceipt.purchase_order_id == po_id, GoodsReceipt.idempotency_key == key)
        )
        if row is not None and row.request_hash != digest:
            raise IdempotencyKeyReusedError()
        return row

    async def receive(
        self,
        *,
        outlet_id: uuid.UUID,
        po_id: uuid.UUID,
        key: str,
        body: dict[str, Any],
        lines: Sequence[ReceiveLine],
        supplier_invoice_no: str | None,
        note: str | None,
    ) -> Received:
        if not (KEY_MIN <= len(key) <= KEY_MAX and KEY_PATTERN.match(key)):
            raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
        digest = body_hash(body)
        done = await self._by_key(po_id, key, digest)  # STEP 0: a completed key answers without any lock
        if done is None:
            try:
                return await self._receive(
                    outlet_id=outlet_id,
                    po_id=po_id,
                    key=key,
                    digest=digest,
                    lines=lines,
                    supplier_invoice_no=supplier_invoice_no,
                    note=note,
                )
            except _ReplayUnderLock as replay:
                await self.uow.rollback()  # nothing of ours was written (and no audit row: nothing happened)
                done = await self.uow.session.get(GoodsReceipt, replay.receipt_id)
                assert done is not None  # noqa: S101 - committed by the winner
        if done.outlet_id != outlet_id:
            raise NotFoundError("Purchase order not found")
        log.info("purchasing.grn_replayed", po_id=str(po_id), receipt_id=str(done.id))
        return Received(done, await self._lines_of(done.id), replayed=True)

    @audit_log(
        "purchasing.po.receive",
        entity="purchase_order",
        entity_arg="po_id",
        snapshot="_snap",
        snapshot_kwargs=True,
    )
    async def _receive(
        self,
        *,
        outlet_id: uuid.UUID,
        po_id: uuid.UUID,
        key: str,
        digest: str,
        lines: Sequence[ReceiveLine],
        supplier_invoice_no: str | None,
        note: str | None,
    ) -> Received:
        session = self.uow.session
        po = await PoLifecycle(session).locked(outlet_id, po_id, None)  # LOCK 1: the order
        winner = await self._by_key(po_id, key, digest)  # a duplicate that waited on the lock finds the winner's
        if winner is not None:
            raise _ReplayUnderLock(winner.id)
        if PoStatus(po.status) not in RECEIVABLE_PO_STATUSES:
            raise InvalidPoTransitionError(f"A {po.status} purchase order cannot take goods.")
        po_lines = {
            ln.id: ln
            for ln in (
                await session.scalars(
                    select(PurchaseOrderLine)
                    .where(PurchaseOrderLine.purchase_order_id == po.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        rules = await self._rules([ln.item_id for ln in po_lines.values()])
        today = await self._outlet_today(outlet_id)
        self._validate(lines, po_lines, rules, today)

        m = Movements(session, "receipt")
        stock = await m.lock(outlet_id, [po_lines[r.po_line_id].item_id for r in lines], create=True)  # LOCK 2
        priced = [
            (
                r,
                po_lines[r.po_line_id],
                po_lines[r.po_line_id].price_per_pack_paise
                if r.price_per_pack_paise is None
                else r.price_per_pack_paise,
            )
            for r in sorted(lines, key=lambda x: str(po_lines[x.po_line_id].item_id))
        ]
        receipt = GoodsReceipt(  # born complete: the table is append-only (no UPDATE, ever)
            id=uuid7(),
            purchase_order_id=po.id,
            outlet_id=outlet_id,
            idempotency_key=key,
            request_hash=digest,
            supplier_invoice_no=supplier_invoice_no,
            note=note,
            total_paise=sum(r.packs * price for r, _, price in priced),
            received_by=self.actor.subject_id,
        )
        session.add(receipt)
        await session.flush()  # first: the FK target of its lines (uq_goods_receipts_po_key: one per key)
        ref = ("goods_receipt", receipt.id)
        actor = ("ADMIN", self.actor.subject_id)
        out: list[GoodsReceiptLine] = []
        for r, pl, price in priced:
            qty, cost = r.packs * pl.pack_size, r.packs * price
            row = stock[pl.item_id]
            batch = m.add_batch(row, qty, BatchSource.GRN, r.expires_on, cost_paise=cost)
            m.ledger(row, LedgerKind.GRN, on_hand=qty, ref=ref, actor=actor, batch_id=batch.id, reason="GRN")
            pl.packs_received += r.packs  # CHECK received_bounds backs the outstanding check above
            out.append(
                GoodsReceiptLine(
                    receipt_id=receipt.id,
                    purchase_order_line_id=pl.id,
                    item_id=pl.item_id,
                    packs=r.packs,
                    pack_size=pl.pack_size,
                    price_per_pack_paise=price,
                    ordered_price_paise=pl.price_per_pack_paise,
                    qty=qty,
                    cost_paise=cost,
                    expires_on=r.expires_on,
                    supplier_batch_code=r.supplier_batch_code,
                    batch_id=batch.id,
                )
            )
        await session.flush()  # the batches (FK target of the receipt lines), ledger rows, order lines
        session.add_all(out)
        po.received_paise += receipt.total_paise
        full = all(pl.packs_received == pl.packs_ordered for pl in po_lines.values())
        PoLifecycle.move(po, PoStatus.RECEIVED if full else PoStatus.PARTIALLY_RECEIVED)
        po.updated_by = self.actor.subject_id
        await self._remember_prices(po.supplier_id, out)
        await session.flush()  # the order's version (the event's aggregate_version)
        await m.watch_levels(list(stock.values()))  # goods in: re-arms StockLow where available is back up
        await write_outbox_events(session, [goods_received(po, receipt, out)])
        log.info(
            "purchasing.goods_received",
            po_id=str(po.id),
            receipt_id=str(receipt.id),
            lines=len(out),
            status=po.status,
        )
        return Received(receipt, out, replayed=False)

    # ------------------------------------------------------------------ helpers
    async def _rules(self, item_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, DeductionRule]:
        rows = await self.uow.session.execute(
            select(InventoryItem.id, InventoryItem.deduction_rule).where(InventoryItem.id.in_(list(item_ids)))
        )
        return {i: DeductionRule(r) for i, r in rows.tuples()}

    async def _outlet_today(self, outlet_id: uuid.UUID) -> date:
        # 8c-2 Part 0: the shared definition (DB clock, the outlet's time zone), not the app server's clock
        today: date = await local_today(self.uow.session, outlet_id)
        return today

    @staticmethod
    def _validate(
        lines: Sequence[ReceiveLine],
        po_lines: dict[uuid.UUID, PurchaseOrderLine],
        rules: dict[uuid.UUID, DeductionRule],
        today: date,
    ) -> None:
        if not lines:
            raise GrnInvalidError("A goods receipt has at least one line.")
        ids = [r.po_line_id for r in lines]
        if len(set(ids)) != len(ids):
            raise GrnInvalidError("An order line appears twice; give it once with the total packs.")
        for r in lines:
            pl = po_lines.get(r.po_line_id)
            if pl is None:
                raise GrnInvalidError("A line is not on this purchase order.")
            outstanding = pl.packs_ordered - pl.packs_received
            if r.packs > outstanding:
                raise GrnOverReceiptError(f"{outstanding} pack(s) are still outstanding on a line; {r.packs} given.")
            if rules[pl.item_id] == DeductionRule.FEFO and r.expires_on is None:
                raise GrnInvalidError("An ingredient used by expiry date (FEFO) needs its use-by date.")
            if r.expires_on is not None and r.expires_on < today:
                raise GrnInvalidError("Goods already past their use-by date cannot be received.")

    async def _remember_prices(self, supplier_id: uuid.UUID, lines: Sequence[GoodsReceiptLine]) -> None:
        """The supplier's last price per pack (and pack) for each item: ONE upsert (feeds the reorder suggestion)."""
        if not lines:
            return
        stmt = insert(SupplierItem).values(
            [
                {
                    "supplier_id": supplier_id,
                    "item_id": ln.item_id,
                    "pack_size": ln.pack_size,
                    "last_price_paise": ln.price_per_pack_paise,
                }
                for ln in lines
            ]
        )
        await self.uow.session.execute(
            stmt.on_conflict_do_update(
                index_elements=["supplier_id", "item_id"],
                set_={
                    "pack_size": stmt.excluded.pack_size,
                    "last_price_paise": stmt.excluded.last_price_paise,
                    "updated_at": datetime.now(UTC),
                },
            )
        )
