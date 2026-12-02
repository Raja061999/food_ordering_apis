"""
PURPOSE:    Customer catalog reads for ONE outlet: product list (search, filters, sorts, keyset), product detail and
            the menu tree. Every price is the outlet's effective price: COALESCE(override.price, variant.price).
LAYER:      modules / catalog (persistence, read side)
DEPENDS ON: SQLAlchemy Core, modules.catalog.models, modules.outlets.models, modules.catalog.composite
USED BY:    modules.catalog.cache.CachedProductRepository (Proxy) -> modules.catalog.router_customer

Results are JSON-ready dicts (or None = outlet/product not visible), so the cache proxy can store them as-is.

Query budget (cache miss):
  list    3 queries: outlet visible? / one page of products (LATERAL effective price + combo availability) /
          the page's variants (one IN query, no N+1)
  detail  3-4 queries: outlet / product / variants / (combo components)
  menu    3 queries: outlet / category subtree (recursive CTE) / per-product outlet aggregates
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import orjson
from sqlalchemy import (
    Float,
    Select,
    and_,
    case,
    cast,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.common.static_data.catalog import (
    PRODUCT_PAGE_MAX,
    OutletStatus,
    ProductKind,
    ProductSort,
    ProductStatus,
)
from app.common.static_data.upload_rules import public_image_urls
from app.core.exceptions import InvalidInputError
from app.modules.catalog.availability import combo_blocked
from app.modules.catalog.composite import (
    CategoryNode,
    ComboComponent,
    ComboNode,
    MenuNode,
    ProductNode,
    ProductSummaryNode,
    VariantView,
)
from app.modules.catalog.models import Category, ComboItem, OutletVariantOverride, Product, ProductVariant
from app.modules.outlets.models import Outlet

MENU_MAX_PRODUCTS = 500

# RULE: predicates that select a PARTIAL index are rendered as SQL literals, never bind parameters. asyncpg reuses
# prepared statements and Postgres may switch them to a GENERIC plan, where `status = $1` cannot prove the index
# predicate `status = 'PUBLISHED'`, silently disabling ix_products_visible_* / ix_products_name_trgm
# (measured: search fell back to a Seq Scan). Literals keep the partial indexes usable in every plan.
PUBLISHED: ColumnElement[str] = literal_column(f"'{ProductStatus.PUBLISHED.value}'")
ACTIVE_OUTLET: ColumnElement[str] = literal_column(f"'{OutletStatus.ACTIVE.value}'")


@dataclass(frozen=True, slots=True)
class ProductQuery:
    """Customer list parameters (normalised; also the cache key input)."""

    q: str | None = None
    category_id: uuid.UUID | None = None
    veg: bool | None = None
    min_price: int | None = None
    max_price: int | None = None
    sort: ProductSort = ProductSort.NAME
    cursor: str | None = None
    limit: int = 20

    @property
    def effective_sort(self) -> ProductSort:
        """RULE: relevance needs a search term; without one it means name order."""
        return ProductSort.NAME if self.sort == ProductSort.RELEVANCE and not self.q else self.sort

    def cache_fields(self) -> dict[str, Any]:
        return {
            "q": self.q.lower() if self.q else None,
            "c": str(self.category_id) if self.category_id else None,
            "v": self.veg,
            "p": [self.min_price, self.max_price],
            "s": self.effective_sort.value,
            "k": self.cursor,
            "l": self.limit,
        }


# ---------------------------------------------------------------- keyset cursor
def _sort_key(sort: ProductSort, rank: ColumnElement[Any] | None, ep: Any) -> tuple[ColumnElement[Any], bool]:
    """(key expression, descending). Ties broken by id in the same direction, so (key, id) is a total order."""
    if sort == ProductSort.RELEVANCE and rank is not None:
        return rank, True
    if sort == ProductSort.NEWEST:
        return Product.published_at.expression, True
    if sort in (ProductSort.PRICE_ASC, ProductSort.PRICE_DESC):
        return ep.c.min_price, sort == ProductSort.PRICE_DESC
    return Product.name.expression, False


def _cursor_value(sort: ProductSort, row: Any) -> Any:
    if sort == ProductSort.NEWEST:
        return row.published_at.isoformat()
    if sort in (ProductSort.PRICE_ASC, ProductSort.PRICE_DESC):
        return int(row.min_price)
    if sort == ProductSort.RELEVANCE:
        return float(row.rank)
    return row.name


def encode_cursor(sort: ProductSort, key: Sequence[Any]) -> str:
    raw = orjson.dumps({"s": sort.value, "k": list(key)}, default=str)
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, sort: ProductSort) -> list[Any]:
    """Opaque cursor -> sort key. A cursor from another sort (or garbage) is a 400, never a 500."""
    try:
        data = orjson.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if data["s"] != sort.value or not isinstance(data["k"], list) or len(data["k"]) != 2:
            raise ValueError
        key: list[Any] = data["k"]
        key[1] = uuid.UUID(str(key[1]))
        if sort == ProductSort.NEWEST:
            key[0] = datetime.fromisoformat(str(key[0]))
        elif sort == ProductSort.NAME:
            key[0] = str(key[0])
        else:
            key[0] = float(key[0]) if sort == ProductSort.RELEVANCE else int(key[0])
        return key
    except (ValueError, KeyError, TypeError, binascii.Error, orjson.JSONDecodeError) as exc:
        raise InvalidInputError("Invalid cursor for this sort order") from exc


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class ProductReadRepository:
    """The real subject behind CachedProductRepository (Proxy). Outlet-specific, read-only."""

    def __init__(self, session: AsyncSession, public_media_base: str | None = None) -> None:
        self.session = session
        self.public_media_base = public_media_base

    def _image_url(self, key: str | None) -> str | None:
        return public_image_urls(self.public_media_base, key)[0] if self.public_media_base else None

    def _thumbnails(self, key: str | None) -> dict[str, str] | None:
        return public_image_urls(self.public_media_base, key)[1] if self.public_media_base else None

    # ------------------------------------------------------------ building blocks
    async def _outlet_visible(self, outlet_id: uuid.UUID) -> bool:
        """PERF: PK lookup."""
        stmt = select(literal(1)).where(
            Outlet.id == outlet_id, Outlet.status == ACTIVE_OUTLET, Outlet.deleted_at.is_(None)
        )
        return (await self.session.scalar(stmt)) is not None

    @staticmethod
    def _effective_variants(outlet_id: uuid.UUID) -> tuple[Any, Any, ColumnElement[Any], ColumnElement[Any]]:
        """Variant alias, override alias, effective price, effective availability (for one outlet)."""
        v = aliased(ProductVariant, name="v")
        o = aliased(OutletVariantOverride, name="o")
        price = func.coalesce(o.price_paise, v.price_paise)
        available = func.coalesce(o.is_available, true())
        return v, o, price, available

    def _visible_products(self, outlet_id: uuid.UUID) -> tuple[Select[Any], Any]:
        """
        Visible products with their outlet aggregates: `ep.min_price` (min effective price over active variants)
        and `available`. RULE: a combo is available only if every component variant is active, available at the
        outlet and its product is still published (Composite rule, evaluated in SQL for lists).

        PERF: the LATERAL runs per candidate product via ix_product_variants_product_id (INCLUDE price, is_active)
              + uq_outlet_variant_overrides_outlet_variant probes.
        """
        v, o, price, available = self._effective_variants(outlet_id)
        ep = (
            select(
                func.min(price).label("min_price"),
                func.bool_or(available).label("any_available"),
            )
            .select_from(v)
            .outerjoin(o, and_(o.variant_id == v.id, o.outlet_id == outlet_id))
            .where(v.product_id == Product.id, v.is_active)
            .correlate(Product)
            .lateral("ep")
        )
        blocked = combo_blocked(Product.id, outlet_id)  # THE shared combo rule (catalog.availability)
        is_available = and_(
            ep.c.any_available,
            case((Product.kind == ProductKind.COMBO, not_(blocked)), else_=true()),
        ).label("available")
        stmt = (
            select(
                Product.id,
                Product.name,
                Product.slug,
                Product.kind,
                Product.is_veg,
                Product.spice_level,
                Product.image_key,
                Product.category_id,
                Product.published_at,
                ep.c.min_price,
                is_available,
            )
            .select_from(Product)
            .join(ep, true())
            .join(Category, Category.id == Product.category_id)
            .where(
                Product.status == PUBLISHED,
                Product.deleted_at.is_(None),
                Category.is_active,
                ep.c.min_price.is_not(None),  # no active variant -> not sellable -> hidden
            )
        )
        return stmt, ep

    @staticmethod
    def _subtree_ids(root_id: uuid.UUID) -> Select[Any]:
        """Active category ids under (and including) `root_id`. PERF: recursive CTE on ix_categories_parent_id."""
        tree = select(Category.id).where(Category.id == root_id, Category.is_active).cte("subtree", recursive=True)
        child = aliased(Category, name="child")
        tree = tree.union_all(select(child.id).join(tree, child.parent_id == tree.c.id).where(child.is_active))
        return select(tree.c.id)

    async def _variants(
        self, outlet_id: uuid.UUID, product_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[VariantView]]:
        """Active variants of many products with outlet prices: ONE query (no N+1)."""
        out: dict[uuid.UUID, list[VariantView]] = {pid: [] for pid in product_ids}
        if not product_ids:
            return out
        v, o, price, available = self._effective_variants(outlet_id)
        rows = await self.session.execute(
            select(
                v.id,
                v.product_id,
                v.label,
                v.sku,
                v.weight_grams,
                price.label("price"),
                v.mrp_paise,
                available.label("available"),
            )
            .outerjoin(o, and_(o.variant_id == v.id, o.outlet_id == outlet_id))
            .where(v.product_id.in_(product_ids), v.is_active)
            .order_by(v.product_id, v.sort_order, v.id)
        )
        for r in rows:
            out[r.product_id].append(
                VariantView(str(r.id), r.label, r.sku, r.weight_grams, int(r.price), r.mrp_paise, bool(r.available))
            )
        return out

    # ------------------------------------------------------------ list
    async def list_products(self, outlet_id: uuid.UUID, query: ProductQuery) -> dict[str, Any] | None:
        """One keyset page for the outlet, or None if the outlet is not visible."""
        if not await self._outlet_visible(outlet_id):
            return None
        sort = query.effective_sort
        limit = max(1, min(query.limit, PRODUCT_PAGE_MAX))
        stmt, ep = self._visible_products(outlet_id)
        rank: ColumnElement[Any] | None = None
        if query.q:
            term = query.q.strip()
            # float8 so the cursor value round-trips exactly through JSON
            rank = cast(func.similarity(Product.name, term), Float(precision=53))
            stmt = stmt.add_columns(rank.label("rank")).where(
                or_(Product.name.ilike(f"%{_escape_like(term)}%", escape="\\"), Product.name.op("%")(term))
            )
        if query.category_id:
            stmt = stmt.where(Product.category_id.in_(self._subtree_ids(query.category_id)))
        if query.veg is not None:
            stmt = stmt.where(Product.is_veg.is_(query.veg))
        if query.min_price is not None:
            stmt = stmt.where(ep.c.min_price >= query.min_price)
        if query.max_price is not None:
            stmt = stmt.where(ep.c.min_price <= query.max_price)

        sort_key, descending = _sort_key(sort, rank, ep)
        if query.cursor:
            k0, k1 = decode_cursor(query.cursor, sort)
            row_key = tuple_(sort_key, Product.id)
            stmt = stmt.where(
                row_key < tuple_(literal(k0), literal(k1)) if descending else row_key > tuple_(literal(k0), literal(k1))
            )
        order = (sort_key.desc(), Product.id.desc()) if descending else (sort_key.asc(), Product.id.asc())
        rows = (await self.session.execute(stmt.order_by(*order).limit(limit + 1))).all()

        has_more = len(rows) > limit
        rows = rows[:limit]
        variants = await self._variants(outlet_id, [r.id for r in rows])
        items = [
            {
                "id": str(r.id),
                "type": "combo" if r.kind == ProductKind.COMBO else "product",
                "name": r.name,
                "slug": r.slug,
                "is_veg": r.is_veg,
                "spice_level": r.spice_level,
                "image_key": r.image_key,
                "image_url": self._image_url(r.image_key),
                "thumbnails": self._thumbnails(r.image_key),
                "category_id": str(r.category_id),
                "from_price_paise": int(r.min_price),
                "is_available": bool(r.available),
                "variants": [vv.render() for vv in variants[r.id]],
            }
            for r in rows
        ]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            key_value = _cursor_value(sort, last)
            next_cursor = encode_cursor(sort, [key_value, str(last.id)])
        return {"items": items, "next_cursor": next_cursor, "sort": sort.value, "limit": limit}

    # ------------------------------------------------------------ detail
    async def product_detail(self, outlet_id: uuid.UUID, ref: str) -> dict[str, Any] | None:
        """Product by id or slug with variants (+ combo components), or None if not visible here."""
        if not await self._outlet_visible(outlet_id):
            return None
        try:
            match: ColumnElement[bool] = Product.id == uuid.UUID(ref)
        except ValueError:
            match = Product.slug == ref
        row = (
            await self.session.execute(
                select(Product, Category.name.label("category_name"))
                .join(Category, Category.id == Product.category_id)
                .where(match, Product.status == PUBLISHED, Product.deleted_at.is_(None), Category.is_active)
            )
        ).one_or_none()
        if row is None:
            return None
        product: Product = row[0]
        variants = (await self._variants(outlet_id, [product.id]))[product.id]
        if not variants:
            return None
        extra = {
            "description": product.description,
            "spice_level": product.spice_level,
            "allergens": list(product.allergens),
            "tags": list(product.tags),
            "nutrition": product.nutrition,
            "image_key": product.image_key,
            "image_url": self._image_url(product.image_key),
            "thumbnails": self._thumbnails(product.image_key),
            "category": {"id": str(product.category_id), "name": row.category_name},
        }
        node: MenuNode
        if product.kind == ProductKind.COMBO:
            node = ComboNode(
                str(product.id),
                product.name,
                product.slug,
                product.is_veg,
                variants[0],
                await self._components(outlet_id, product.id),
                extra,
            )
        else:
            node = ProductNode(str(product.id), product.name, product.slug, product.is_veg, variants, extra)
        return node.render()

    async def _components(self, outlet_id: uuid.UUID, combo_id: uuid.UUID) -> list[ComboComponent]:
        """Combo components with outlet prices; a component of an unpublished/deleted product counts as unavailable."""
        v, o, price, available = self._effective_variants(outlet_id)
        cp = aliased(Product, name="cp")
        visible = and_(cp.status == PUBLISHED, cp.deleted_at.is_(None), v.is_active)
        rows = await self.session.execute(
            select(
                ComboItem.qty,
                cp.name.label("product_name"),
                v.id,
                v.label,
                v.sku,
                v.weight_grams,
                price.label("price"),
                v.mrp_paise,
                and_(available, visible).label("available"),
            )
            .join(v, v.id == ComboItem.variant_id)
            .join(cp, cp.id == v.product_id)
            .outerjoin(o, and_(o.variant_id == v.id, o.outlet_id == outlet_id))
            .where(ComboItem.combo_product_id == combo_id)
            .order_by(cp.name)
        )
        return [
            ComboComponent(
                r.product_name,
                VariantView(str(r.id), r.label, r.sku, r.weight_grams, int(r.price), r.mrp_paise, bool(r.available)),
                r.qty,
            )
            for r in rows
        ]

    # ------------------------------------------------------------ menu tree
    async def menu(
        self, outlet_id: uuid.UUID, root_id: uuid.UUID | None, include_products: bool
    ) -> dict[str, Any] | None:
        """
        Category tree (from `root_id` or every root) with "from ₹X", availability and counts rolled up by the
        Composite. `include_products` lists product leaves too (capped at MENU_MAX_PRODUCTS: narrow with root_id).
        """
        if not await self._outlet_visible(outlet_id):
            return None
        tree_rows = await self._category_tree(root_id)
        if root_id is not None and not tree_rows:
            return None
        stmt, _ = self._visible_products(outlet_id)
        stmt = stmt.where(Product.category_id.in_([r.id for r in tree_rows] or [uuid.UUID(int=0)]))
        products = (await self.session.execute(stmt.order_by(Product.name, Product.id))).all()
        if include_products and len(products) > MENU_MAX_PRODUCTS:
            raise InvalidInputError(
                f"Menu has {len(products)} products (max {MENU_MAX_PRODUCTS} with include_products); pass category_id."
            )
        nodes = {r.id: CategoryNode(str(r.id), r.name, r.slug, render_products=include_products) for r in tree_rows}
        roots: list[CategoryNode] = []
        for r in tree_rows:  # rows come parents-first (CTE depth order)
            parent = nodes.get(r.parent_id) if r.parent_id else None
            (parent.add(nodes[r.id]) if parent and r.id != root_id else roots.append(nodes[r.id]))
        for p in products:
            nodes[p.category_id].add(
                ProductSummaryNode(
                    str(p.id),
                    p.name,
                    p.slug,
                    p.kind,
                    p.is_veg,
                    int(p.min_price) if p.min_price is not None else None,
                    bool(p.available),
                )
            )
        rendered = [n.render() for n in roots if n.product_count() > 0]
        return {"categories": rendered, "product_count": sum(n.product_count() for n in roots)}

    async def _category_tree(self, root_id: uuid.UUID | None) -> Sequence[Any]:
        """Active categories via recursive CTE, parents first, siblings by sort_order. PERF: ix_categories_parent_id."""
        start = (Category.id == root_id) if root_id else Category.parent_id.is_(None)
        tree = (
            select(
                Category.id,
                Category.parent_id,
                Category.name,
                Category.slug,
                Category.sort_order,
                literal(1).label("depth"),
            )
            .where(start, Category.is_active)
            .cte("tree", recursive=True)
        )
        child = aliased(Category, name="child")
        tree = tree.union_all(
            select(child.id, child.parent_id, child.name, child.slug, child.sort_order, (tree.c.depth + 1))
            .join(tree, child.parent_id == tree.c.id)
            .where(child.is_active, tree.c.depth < 16)  # SAFETY: bounded even if a cycle slipped in
        )
        rows = await self.session.execute(select(tree).order_by(tree.c.depth, tree.c.sort_order, tree.c.name))
        return rows.all()
