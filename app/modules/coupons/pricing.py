"""
PURPOSE:    Build the CouponEngine's CartSnapshot from (outlet, [(variant_id, qty)], optional location) using
            SERVER prices (the outlet's effective price: override if set, else catalog),
            category ancestry and the database clock.
LAYER:      modules / coupons (application, read side)
DEPENDS ON: SQLAlchemy, catalog + outlets models
USED BY:    modules.coupons.validation (customer validate); Phase 5 cart re-uses it for the price breakdown

RULE: the client sends only variant ids and quantities. Prices, availability, categories and the delivery fee are
      read here; nothing the client claims about money is trusted.
PERF: 3 statements regardless of cart size: outlet + DB clock, lines (one IN query), category ancestry (one recursive
      CTE); + 1 for the delivery zone when a location is given.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, func, literal, not_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.common.static_data.catalog import OutletStatus, ProductStatus
from app.core.exceptions import InvalidInputError, NotFoundError
from app.modules.catalog.availability import combo_blocked
from app.modules.catalog.models import Category, OutletVariantOverride, Product, ProductVariant
from app.modules.coupons.engine import CartLine, CartSnapshot
from app.modules.outlets.models import Outlet
from app.modules.outlets.repository import OutletRepository


class CartPricer:
    """Prices a list of (variant, qty) at one outlet."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def db_now(self) -> datetime:
        """The DATABASE clock (one clock for every app instance; never the app server's)."""
        now: datetime = (await self.session.execute(select(func.now()))).scalar_one()
        return now

    async def snapshot(
        self,
        outlet_id: uuid.UUID,
        items: Sequence[tuple[uuid.UUID, int]],
        *,
        lat: float | None = None,
        lng: float | None = None,
    ) -> CartSnapshot:
        # One statement: the outlet is live AND the database clock (the engine's `now`).
        row = (
            await self.session.execute(
                select(Outlet.id, func.now()).where(
                    Outlet.id == outlet_id, Outlet.status == OutletStatus.ACTIVE, Outlet.deleted_at.is_(None)
                )
            )
        ).first()
        if row is None:
            raise NotFoundError("Outlet not found")
        now: datetime = row[1]
        variant_ids = list({variant_id for variant_id, _ in items})
        o = aliased(OutletVariantOverride)
        rows = (
            await self.session.execute(
                select(
                    ProductVariant.id,
                    ProductVariant.product_id,
                    Product.category_id,
                    func.coalesce(o.price_paise, ProductVariant.price_paise).label("price"),
                )
                .join(Product, Product.id == ProductVariant.product_id)
                .join(Category, Category.id == Product.category_id)
                .outerjoin(o, and_(o.variant_id == ProductVariant.id, o.outlet_id == outlet_id))
                .where(
                    ProductVariant.id.in_(variant_ids),
                    ProductVariant.is_active,
                    Product.status == ProductStatus.PUBLISHED,
                    Product.deleted_at.is_(None),
                    Category.is_active,
                    func.coalesce(o.is_available, true()),
                    not_(combo_blocked(Product.id, outlet_id)),  # a combo needs its components (the menu's rule)
                )
            )
        ).all()
        found = {r.id: r for r in rows}
        missing = [str(v) for v in variant_ids if v not in found]
        if missing:
            raise InvalidInputError(f"Not available at this outlet: {', '.join(missing[:10])}")
        ancestry = await self._ancestry({r.category_id for r in rows})
        lines = tuple(
            CartLine(
                line_no=index,
                variant_id=variant_id,
                product_id=found[variant_id].product_id,
                category_ids=ancestry[found[variant_id].category_id],
                qty=qty,
                unit_price_paise=int(found[variant_id].price),
            )
            for index, (variant_id, qty) in enumerate(items, start=1)
        )
        return CartSnapshot(
            outlet_id=outlet_id,
            lines=lines,
            delivery_fee_paise=await self._delivery_fee(outlet_id, lat, lng),
            now=now,
        )

    async def _ancestry(self, category_ids: set[uuid.UUID]) -> dict[uuid.UUID, frozenset[uuid.UUID]]:
        """category -> {category and all its ancestors}, one recursive CTE (bounded depth)."""
        if not category_ids:
            return {}
        up = (
            select(Category.id.label("leaf"), Category.id.label("node"), Category.parent_id, literal(1).label("d"))
            .where(Category.id.in_(category_ids))
            .cte("up", recursive=True)
        )
        parent = aliased(Category)
        up = up.union_all(
            select(up.c.leaf, parent.id, parent.parent_id, up.c.d + 1)
            .join(parent, parent.id == up.c.parent_id)
            .where(up.c.d < 32)
        )
        out: dict[uuid.UUID, set[uuid.UUID]] = {cid: set() for cid in category_ids}
        for leaf, node in (await self.session.execute(select(up.c.leaf, up.c.node))).all():
            out[leaf].add(node)
        return {k: frozenset(v) for k, v in out.items()}

    async def _delivery_fee(self, outlet_id: uuid.UUID, lat: float | None, lng: float | None) -> int:
        """Fee of the outlet's fastest zone covering the point; no location = pickup (0)."""
        if lat is None or lng is None:
            return 0
        zones = [
            z for z in await OutletRepository(self.session).serviceable(lat=lat, lng=lng) if z.outlet.id == outlet_id
        ]
        if not zones:
            raise InvalidInputError("This outlet does not deliver to that location.")
        return zones[0].fee_paise
