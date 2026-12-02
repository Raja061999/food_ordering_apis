"""
PURPOSE:    A customer's live order status (7b, SPEC 1C): `WS /api/v1/customer/orders/{order_id}/stream`. Snapshot = the
            order's status, version, payment / refund state and timeline; live = its status events (confirmed,
            preparing, ready, delivered, rejected, cancelled, modified) relayed from foodapp.orders.events.v1.
LAYER:      modules / orders (WebSocket)
DEPENDS ON: live.session, orders.repository, orders.models
USED BY:    orders.router (the websocket route)
RULE: only the order's own customer (someone else's order -> 4404, exactly like the HTTP IDOR rule).
"""

from __future__ import annotations

import uuid
from typing import ClassVar

from sqlalchemy import select

from app.common.static_data.live import LiveClose, LiveStream
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.live.session import LiveDeniedError, LiveFeed, Snapshot
from app.modules.auth.principal import Principal
from app.modules.orders.models import Order
from app.modules.orders.repository import OrderRepository


class OrderStatusFeed(LiveFeed):
    """One order's status for its customer (see module docstring)."""

    stream: ClassVar[LiveStream] = LiveStream.ORDER
    surface: ClassVar[Surface] = Surface.CUSTOMER

    async def authorize(self, principal: Principal) -> str:
        try:
            order_id = uuid.UUID(self.params["order_id"])
        except (KeyError, ValueError):
            raise LiveDeniedError(LiveClose.NOT_FOUND, "order not found") from None
        async with self.container.session_factory() as session:
            owner = await session.scalar(select(Order.customer_id).where(Order.id == order_id))
        if owner != principal.subject_id:
            raise LiveDeniedError(LiveClose.NOT_FOUND, "order not found")  # IDOR: someone else's = not found
        return str(order_id)

    async def snapshot(self, key: str) -> Snapshot:
        async with UnitOfWork(self.container.session_factory) as uow:
            order = await uow.session.get(Order, uuid.UUID(key), populate_existing=True)
            assert order is not None  # noqa: S101 - authorized above; orders are never deleted
            timeline = await uow.repo(OrderRepository).timeline(order.id)
            version = order.version
            data: dict[str, object] = {
                "order_id": key,
                "status": order.status,
                "version": version,
                "payment_status": order.payment_status,
                "refund_due_paise": order.refund_due_paise,
                "reject_reason": order.reject_reason,
                "cancel_reason": order.cancel_reason,
                "timeline": [
                    {"from_status": e.from_status, "to_status": e.to_status, "at": e.created_at.isoformat()}
                    for e in timeline
                ],
            }
        return Snapshot(data=data, versions={key: version})
