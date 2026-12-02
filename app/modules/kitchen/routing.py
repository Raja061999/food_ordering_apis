"""
PURPOSE:    Station routing (7a decision D5): which kitchen station cooks each order line.
            product.station_code, else its category's station_code, else MAIN; a code the outlet has no ACTIVE
            station for -> MAIN (a ticket is never lost because a station was switched off).
LAYER:      modules / kitchen (domain + read)
DEPENDS ON: catalog.models, kitchen.models, orders.models, static_data.kitchen
USED BY:    kitchen.tickets (KOT creation)
PERF: two queries whatever the order size: the lines' products joined to their categories (PK lookups), and the
      outlet's active station codes (uq_kitchen_stations_outlet_code).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.kitchen import DEFAULT_STATION
from app.modules.catalog.models import Category, Product
from app.modules.kitchen.models import KitchenStation
from app.modules.orders.models import OrderItem


async def route_lines(
    session: AsyncSession, outlet_id: uuid.UUID, items: Sequence[OrderItem]
) -> dict[str, list[OrderItem]]:
    """Order lines grouped by station code, stations in code order (a stable KOT numbering order)."""
    product_ids = {i.product_id for i in items}
    wanted = dict(
        (
            await session.execute(
                select(Product.id, func.coalesce(Product.station_code, Category.station_code))
                .join(Category, Category.id == Product.category_id)
                .where(Product.id.in_(product_ids))
            )
        )
        .tuples()
        .all()
    )
    active = set(
        (
            await session.scalars(
                select(KitchenStation.code).where(KitchenStation.outlet_id == outlet_id, KitchenStation.is_active)
            )
        ).all()
    )
    routed: dict[str, list[OrderItem]] = {}
    for item in items:
        code = wanted.get(item.product_id)
        station = code if code in active else DEFAULT_STATION
        routed.setdefault(station, []).append(item)
    return dict(sorted(routed.items()))
