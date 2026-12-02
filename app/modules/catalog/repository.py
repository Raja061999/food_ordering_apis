"""
PURPOSE:    Admin-side catalog persistence: category tree queries (recursive CTEs for depth / subtree / cycle checks),
            products, variants, combo items, outlet variant overrides.
LAYER:      modules / catalog (persistence)
DEPENDS ON: SQLAlchemy, modules.catalog.models
USED BY:    modules.catalog.service
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.common.base.repository import BaseRepository
from app.modules.catalog.models import Category, ComboItem, OutletVariantOverride, Product, ProductVariant

CTE_GUARD = 32  # SAFETY: recursion bound even if a cycle existed in data


class CategoryRepository(BaseRepository[Category]):
    """The category tree (adjacency list)."""

    model = Category

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_slug(self, slug: str) -> Category | None:
        """PERF: uq_categories_slug."""
        return (await self.session.scalars(select(Category).where(Category.slug == slug))).one_or_none()

    async def depth(self, category_id: uuid.UUID) -> int:
        """Depth of a node (root = 1): walk UP the parents with a recursive CTE. PERF: PK per level."""
        up = select(Category.id, Category.parent_id, literal(1).label("d")).where(Category.id == category_id)
        anc = up.cte("ancestors", recursive=True)
        parent = aliased(Category, name="parent")
        anc = anc.union_all(
            select(parent.id, parent.parent_id, anc.c.d + 1)
            .join(anc, parent.id == anc.c.parent_id)
            .where(anc.c.d < CTE_GUARD)
        )
        return int(await self.session.scalar(select(func.coalesce(func.max(anc.c.d), 0))) or 0)

    async def subtree(self, category_id: uuid.UUID) -> list[tuple[uuid.UUID, int]]:
        """(id, relative depth) of the node and all descendants (node = 1). PERF: ix_categories_parent_id."""
        down = select(Category.id, literal(1).label("d")).where(Category.id == category_id).cte("sub", recursive=True)
        child = aliased(Category, name="child")
        down = down.union_all(
            select(child.id, down.c.d + 1).join(down, child.parent_id == down.c.id).where(down.c.d < CTE_GUARD)
        )
        return [(r.id, int(r.d)) for r in (await self.session.execute(select(down.c.id, down.c.d))).all()]

    async def tree(self) -> Sequence[Any]:
        """Every category with its depth, parents first (admin view, includes inactive)."""
        roots = select(
            Category.id,
            Category.parent_id,
            Category.name,
            Category.slug,
            Category.sort_order,
            Category.is_active,
            Category.description,
            literal(1).label("depth"),
        ).where(Category.parent_id.is_(None))
        t = roots.cte("tree", recursive=True)
        child = aliased(Category, name="child")
        t = t.union_all(
            select(
                child.id,
                child.parent_id,
                child.name,
                child.slug,
                child.sort_order,
                child.is_active,
                child.description,
                t.c.depth + 1,
            )
            .join(t, child.parent_id == t.c.id)
            .where(t.c.depth < CTE_GUARD)
        )
        return (await self.session.execute(select(t).order_by(t.c.depth, t.c.sort_order, t.c.name))).all()

    async def has_children(self, category_id: uuid.UUID) -> bool:
        stmt = select(literal(1)).where(Category.parent_id == category_id).limit(1)
        return (await self.session.scalar(stmt)) is not None

    async def has_products(self, category_id: uuid.UUID) -> bool:
        """PERF: ix_products_category_id (partial on not deleted)."""
        stmt = select(literal(1)).where(Product.category_id == category_id, Product.deleted_at.is_(None)).limit(1)
        return (await self.session.scalar(stmt)) is not None

    async def set_active(self, ids: Sequence[uuid.UUID], active: bool) -> None:
        for category in (await self.session.scalars(select(Category).where(Category.id.in_(ids)))).all():
            category.is_active = active
        await self.session.flush()


class ProductRepository(BaseRepository[Product]):
    """Products, variants, combo items."""

    model = Product

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_slug(self, slug: str) -> Product | None:
        """PERF: uq_products_slug (partial)."""
        return (await self.session.scalars(self._select().where(Product.slug == slug))).one_or_none()

    async def admin_page(
        self,
        *,
        limit: int,
        before_id: uuid.UUID | None,
        status: str | None,
        category_id: uuid.UUID | None,
        q: str | None,
    ) -> Sequence[Product]:
        """Newest first (keyset on UUIDv7 id)."""
        stmt = self._select().order_by(Product.id.desc()).limit(max(1, min(limit, 100)))
        if before_id:
            stmt = stmt.where(Product.id < before_id)
        if status:
            stmt = stmt.where(Product.status == status)
        if category_id:
            stmt = stmt.where(Product.category_id == category_id)
        if q:
            stmt = stmt.where(Product.name.ilike(f"%{q.replace('%', '').replace('_', '')}%"))
        return (await self.session.scalars(stmt)).all()

    async def variants(self, product_id: uuid.UUID) -> Sequence[ProductVariant]:
        """PERF: ix_product_variants_product_id."""
        stmt = (
            select(ProductVariant)
            .where(ProductVariant.product_id == product_id)
            .order_by(ProductVariant.sort_order, ProductVariant.id)
        )
        return (await self.session.scalars(stmt)).all()

    async def variants_for(self, product_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[ProductVariant]]:
        out: dict[uuid.UUID, list[ProductVariant]] = {pid: [] for pid in product_ids}
        if product_ids:
            stmt = (
                select(ProductVariant)
                .where(ProductVariant.product_id.in_(product_ids))
                .order_by(ProductVariant.product_id, ProductVariant.sort_order)
            )
            for v in (await self.session.scalars(stmt)).all():
                out[v.product_id].append(v)
        return out

    async def variant(self, variant_id: uuid.UUID) -> ProductVariant | None:
        return await self.session.get(ProductVariant, variant_id)

    async def variants_with_products(self, variant_ids: Sequence[uuid.UUID]) -> list[tuple[ProductVariant, Product]]:
        rows = await self.session.execute(
            select(ProductVariant, Product)
            .join(Product, Product.id == ProductVariant.product_id)
            .where(ProductVariant.id.in_(variant_ids))
        )
        return [(v, p) for v, p in rows.all()]

    async def sku_taken(self, sku: str) -> bool:
        """PERF: uq_product_variants_sku."""
        return (await self.session.scalar(select(literal(1)).where(ProductVariant.sku == sku))) is not None

    async def combo_items(self, combo_id: uuid.UUID) -> Sequence[ComboItem]:
        return (await self.session.scalars(select(ComboItem).where(ComboItem.combo_product_id == combo_id))).all()

    async def replace_combo_items(self, combo_id: uuid.UUID, items: Sequence[tuple[uuid.UUID, int]]) -> None:
        await self.session.execute(delete(ComboItem).where(ComboItem.combo_product_id == combo_id))
        self.session.add_all([ComboItem(combo_product_id=combo_id, variant_id=v, qty=q) for v, q in items])
        await self.session.flush()


class OverrideRepository(BaseRepository[OutletVariantOverride]):
    """Per-outlet price / availability overrides."""

    model = OutletVariantOverride

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def find(self, outlet_id: uuid.UUID, variant_id: uuid.UUID) -> OutletVariantOverride | None:
        """PERF: uq_outlet_variant_overrides_outlet_variant. populate_existing: re-read on retry."""
        stmt = (
            select(OutletVariantOverride)
            .where(OutletVariantOverride.outlet_id == outlet_id, OutletVariantOverride.variant_id == variant_id)
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt)).one_or_none()

    async def for_outlet(self, outlet_id: uuid.UUID) -> list[tuple[OutletVariantOverride, ProductVariant, Product]]:
        rows = await self.session.execute(
            select(OutletVariantOverride, ProductVariant, Product)
            .join(ProductVariant, ProductVariant.id == OutletVariantOverride.variant_id)
            .join(Product, Product.id == ProductVariant.product_id)
            .where(OutletVariantOverride.outlet_id == outlet_id)
            .order_by(Product.name, ProductVariant.sort_order)
        )
        return [(o, v, p) for o, v, p in rows.all()]
