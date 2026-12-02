"""
PURPOSE:    Order persistence: insert a placed order (+ lines + first log row), the customer's order history (keyset),
            one order with its lines (owner-checked), its lines / timeline (5c), open-order and prior-order lookups.
LAYER:      modules / orders (persistence)
DEPENDS ON: SQLAlchemy, orders.models, static_data.order_status
USED BY:    orders.service / ports, checkout.states (placement)
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import exists, func, literal, select, tuple_

from app.common.base.repository import BaseRepository
from app.common.static_data.order_status import NOT_A_PRIOR_ORDER, OPEN_STATUSES
from app.modules.orders.models import Order, OrderItem, OrderStatusLog


class OrderRepository(BaseRepository[Order]):
    model = Order

    async def add_placed(self, order: Order, items: Sequence[OrderItem], log: OrderStatusLog) -> None:
        """Flush the order first (the FK target), then its lines and log row, in the caller's transaction."""
        self.session.add(order)
        await self.session.flush()
        self.session.add_all([*items, log])
        await self.session.flush()

    async def by_saga(self, saga_id: uuid.UUID) -> Order | None:
        """PERF: uq_orders_checkout_saga."""
        return (await self.session.scalars(select(Order).where(Order.checkout_saga_id == saga_id))).one_or_none()

    async def page(
        self, customer_id: uuid.UUID, *, limit: int, before: tuple[datetime, uuid.UUID] | None
    ) -> list[Order]:
        """My orders, newest first. PERF: ix_orders_customer_placed (customer_id, placed_at DESC, id DESC) range."""
        stmt = select(Order).where(Order.customer_id == customer_id)
        if before is not None:
            stmt = stmt.where(tuple_(Order.placed_at, Order.id) < tuple_(literal(before[0]), literal(before[1])))
        stmt = stmt.order_by(Order.placed_at.desc(), Order.id.desc()).limit(limit)
        return list((await self.session.scalars(stmt)).all())

    async def owned_with_items(
        self, customer_id: uuid.UUID, order_id: uuid.UUID
    ) -> tuple[Order, list[OrderItem], list[OrderStatusLog]] | None:
        """PK + owner (another customer's id = None -> 404). 3 PK / index range reads."""
        order = (
            await self.session.scalars(select(Order).where(Order.id == order_id, Order.customer_id == customer_id))
        ).one_or_none()
        if order is None:
            return None
        items = (
            await self.session.scalars(
                select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.line_no)
            )
        ).all()
        log = (
            await self.session.scalars(
                select(OrderStatusLog)
                .where(OrderStatusLog.order_id == order_id)
                .order_by(OrderStatusLog.created_at, OrderStatusLog.id)
            )
        ).all()
        return order, list(items), list(log)

    async def items(self, order_id: uuid.UUID) -> list[OrderItem]:
        """An order's lines in order. PERF: order_items PK range (order_id leading)."""
        stmt = select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.line_no)
        return list((await self.session.scalars(stmt)).all())

    async def timeline(self, order_id: uuid.UUID) -> list[OrderStatusLog]:
        """PERF: ix_order_status_log_order (order_id, created_at)."""
        stmt = (
            select(OrderStatusLog)
            .where(OrderStatusLog.order_id == order_id)
            .order_by(OrderStatusLog.created_at, OrderStatusLog.id)
        )
        return list((await self.session.scalars(stmt)).all())

    async def has_open(self, customer_id: uuid.UUID) -> bool:
        """PERF: ix_orders_customer_open (partial on the open statuses: the predicate below matches it)."""
        stmt = select(exists().where(Order.customer_id == customer_id, Order.status.in_(sorted(OPEN_STATUSES))))
        return bool(await self.session.scalar(stmt))

    async def count_prior(self, customer_ids: Sequence[uuid.UUID]) -> int:
        """Orders that happened (not cancelled / rejected) across an identity's accounts. PERF: ix_orders_customer_*."""
        stmt = select(func.count()).where(
            Order.customer_id.in_(list(customer_ids)), Order.status.not_in(sorted(NOT_A_PRIOR_ORDER))
        )
        return int(await self.session.scalar(stmt) or 0)
