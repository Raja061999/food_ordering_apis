"""
PURPOSE:    The order-side adapters of ports other modules defined before orders existed:
              - SqlOrderPort  (customers.ports.OrderPort): "does this customer have an open order?" (account deletion)
              - OrderHistory  (coupons.engine.OrderHistoryProvider): prior orders across an identity's accounts
                (the "first order only" rule; ids = the customer + its linked deleted accounts, ADR 0020).
LAYER:      modules / orders (adapters)
DEPENDS ON: orders.repository
USED BY:    customers.ports.deletion_ports, coupons.validation, cart.pricing_loader
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.orders.repository import OrderRepository


class SqlOrderPort:
    """OrderPort over orders: open = any status in OPEN_STATUSES (one index probe)."""

    def __init__(self, session: AsyncSession) -> None:
        self.orders = OrderRepository(session)

    async def has_open_orders(self, customer_id: uuid.UUID) -> bool:
        return await self.orders.has_open(customer_id)


class OrderHistory:
    """OrderHistoryProvider over orders: one count over all the identity's account ids."""

    def __init__(self, session: AsyncSession) -> None:
        self.orders = OrderRepository(session)

    async def prior_orders(self, customer_ids: Sequence[uuid.UUID]) -> int:
        return await self.orders.count_prior(customer_ids)
