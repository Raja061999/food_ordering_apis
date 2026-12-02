"""
PURPOSE:    The customer's order reads: history (keyset pages, newest first), one order (owner-checked, with its
            modify deadline) and its revisions (5c: list, and one with the computed diff).
LAYER:      modules / orders (application)
DEPENDS ON: orders.repository, orders.schemas
USED BY:    orders.router, orders.changes (modifiable_until)
"""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import datetime, timedelta

import orjson

from app.common.base.service import BaseService
from app.common.static_data.pos import Fulfilment
from app.core.config import Settings
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.delivery.customer_view import customer_delivery
from app.modules.orders.models import Order
from app.modules.orders.repository import OrderRepository
from app.modules.orders.revisions import RevisionHistory, diff, state_of_order, state_of_revision
from app.modules.orders.schemas import (
    OrderDetailOut,
    OrderPageOut,
    OrderSummaryOut,
    RevisionDetailOut,
    RevisionSummaryOut,
)
from app.modules.orders.states import state_of

PAGE_MAX = 50


def encode_cursor(placed_at: datetime, order_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(orjson.dumps([placed_at.isoformat(), str(order_id)])).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = orjson.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return datetime.fromisoformat(raw[0]), uuid.UUID(raw[1])
    except (binascii.Error, ValueError, TypeError, IndexError, orjson.JSONDecodeError):
        raise InvalidInputError("Invalid cursor") from None


def modifiable_until(order: Order, settings: Settings) -> datetime | None:
    """End of the modify window (from pending_at, DB clock), or None once no modify is possible (status / limit)."""
    if not state_of(order).can_customer_modify or order.modification_count >= settings.ORDER_MAX_MODIFICATIONS:
        return None
    return order.pending_at + timedelta(seconds=settings.ORDER_MODIFY_WINDOW_S)


class OrderReadService(BaseService):
    def __init__(self, uow: UnitOfWork, settings: Settings) -> None:
        super().__init__(uow)
        self.settings = settings

    @property
    def orders(self) -> OrderRepository:
        return self.uow.repo(OrderRepository)

    async def page(self, customer_id: uuid.UUID, *, limit: int, cursor: str | None) -> OrderPageOut:
        size = max(1, min(limit, PAGE_MAX))
        rows = await self.orders.page(customer_id, limit=size + 1, before=decode_cursor(cursor) if cursor else None)
        more = len(rows) > size
        rows = rows[:size]
        nxt = encode_cursor(rows[-1].placed_at, rows[-1].id) if more and rows else None
        return OrderPageOut(items=[OrderSummaryOut.of(o) for o in rows], next_cursor=nxt)

    async def detail(self, customer_id: uuid.UUID, order_id: uuid.UUID) -> OrderDetailOut:
        found = await self.orders.owned_with_items(customer_id, order_id)
        if found is None:
            raise NotFoundError("Order not found")  # IDOR: someone else's order is "not found"
        out = OrderDetailOut.detail(*found, modifiable_until=modifiable_until(found[0], self.settings))
        if found[0].fulfilment == Fulfilment.DELIVERY:
            out.delivery = await customer_delivery(self.uow.session, self.settings, found[0].id)
        return out

    async def _owned(self, customer_id: uuid.UUID, order_id: uuid.UUID) -> Order:
        order = await self.orders.get(order_id)
        if order is None or order.customer_id != customer_id:
            raise NotFoundError("Order not found")
        return order

    async def revisions(self, customer_id: uuid.UUID, order_id: uuid.UUID) -> list[RevisionSummaryOut]:
        """PERF: orders PK + uq_order_revisions_order_no range."""
        order = await self._owned(customer_id, order_id)
        return [RevisionSummaryOut.of(r) for r in await RevisionHistory(self.uow.session).all_for(order.id)]

    async def revision(self, customer_id: uuid.UUID, order_id: uuid.UUID, revision_no: int) -> RevisionDetailOut:
        """Revision n (the state BEFORE modification n), the state after it (n + 1, or the live order), the diff."""
        order = await self._owned(customer_id, order_id)
        rev, nxt = await RevisionHistory(self.uow.session).pair(order.id, revision_no)
        if rev is None:
            raise NotFoundError("Revision not found")
        before = state_of_revision(rev)
        after = state_of_revision(nxt) if nxt is not None else state_of_order(order, await self.orders.items(order.id))
        summary = RevisionSummaryOut.of(rev).model_dump()
        return RevisionDetailOut(**summary, before=before, after=after, diff=diff(before, after))
