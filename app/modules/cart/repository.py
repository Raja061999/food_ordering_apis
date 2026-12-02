"""
PURPOSE:    Cart data access: find / create-or-get (race-safe) / lock carts, the atomic line upsert, the availability
            view of the lines, and the deletion used by account deletion.
LAYER:      modules / cart (persistence)
DEPENDS ON: SQLAlchemy, cart + catalog + outlets models
USED BY:    modules.cart.service, modules.customers.profile_service (account deletion)

PERF / CONCURRENCY:
  - "my cart": uq_carts_active_customer (partial unique); guest: uq_carts_guest_token_hash.
  - create-or-get = INSERT ... ON CONFLICT DO NOTHING on the partial unique index, then SELECT ... FOR UPDATE:
    two first adds at once create ONE cart.
  - add = ONE statement: INSERT ... ON CONFLICT (cart_id, variant_id) DO UPDATE SET qty = LEAST(qty + new, cap),
    under the cart row lock (the lock also makes the distinct-lines cap exact).
  - several carts are locked in ascending id order (merge, deletion): no deadlock between them.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, literal, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
from sqlalchemy.orm import aliased

from app.common.base.repository import BaseRepository
from app.common.ids import uuid7
from app.common.static_data.cart import CartStatus, LineUnavailableReason
from app.common.static_data.catalog import OutletStatus, ProductStatus
from app.modules.cart.models import Cart, CartItem
from app.modules.catalog.availability import combo_blocked
from app.modules.catalog.models import Category, OutletVariantOverride, Product, ProductVariant
from app.modules.inventory.availability import portions_of
from app.modules.outlets.models import Outlet


@dataclass(frozen=True, slots=True)
class LineView:
    """One cart line with its availability at the cart's outlet (no price: 5a-2 prices it)."""

    variant_id: uuid.UUID
    product_id: uuid.UUID
    product_name: str
    variant_label: str
    qty: int
    available: bool
    reason: LineUnavailableReason | None


def unavailable_reason(r: Any) -> LineUnavailableReason | None:
    """
    THE line availability rule (add time, the line view, and the priced-cart loader's `_unavailable`): unpublished /
    deleted product or inactive category, inactive variant, outlet override, combo with an unorderable component;
    8c-3a: the outlet cannot make the cart's quantity (cart_shortage over EVERY line: what checkout's hold refuses).
    """
    if r.status != ProductStatus.PUBLISHED or r.deleted_at is not None or not r.category_active:
        return LineUnavailableReason.NOT_PUBLISHED
    if not r.is_active:
        return LineUnavailableReason.VARIANT_INACTIVE
    if r.is_available is False:
        return LineUnavailableReason.UNAVAILABLE_AT_OUTLET
    if r.combo_blocked:
        return LineUnavailableReason.COMBO_COMPONENT_UNAVAILABLE
    if getattr(r, "out_of_stock", False):  # 8c-3a: the shared stock rule (absent where stock is not judged)
        return LineUnavailableReason.OUT_OF_STOCK
    return None


@dataclass(frozen=True, slots=True)
class Orderable:
    """Add-time facts: the outlet exists and is ACTIVE; why not orderable; units makeable now (None = untracked)."""

    outlet_ok: bool
    reason: LineUnavailableReason | None
    portions: int | None
    in_cart: int


def cart_short(outlet_id: uuid.UUID, cart_id: uuid.UUID) -> ColumnElement[bool]:
    """
    For a row of cart_items: does this line use an ingredient that the WHOLE cart needs more of than is free (the
    shared rule cart_shortage, migration 0040; what checkout's hold would refuse)? One correlated set, any cart size.
    """
    ci = aliased(CartItem, name="ci")
    ids = select(func.array_agg(aggregate_order_by(ci.variant_id, ci.variant_id))).where(ci.cart_id == cart_id)
    qtys = select(func.array_agg(aggregate_order_by(ci.qty, ci.variant_id))).where(ci.cart_id == cart_id)
    short = func.cart_shortage(outlet_id, ids.scalar_subquery(), qtys.scalar_subquery()).table_valued("variant_id")
    return CartItem.variant_id.in_(select(short.c.variant_id))


class CartRepository(BaseRepository[Cart]):
    """Carts and their lines."""

    model = Cart

    # ------------------------------------------------------------------ find / create / lock
    async def active_for_customer(self, customer_id: uuid.UUID, *, for_update: bool = False) -> Cart | None:
        """PERF: uq_carts_active_customer."""
        stmt = select(Cart).where(Cart.customer_id == customer_id, Cart.status == CartStatus.ACTIVE)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.session.scalars(stmt)).one_or_none()

    async def ensure_active_for_customer(
        self, customer_id: uuid.UUID, expires_at: datetime, *, lock: bool = True
    ) -> Cart:
        """
        The customer's ACTIVE cart, created if missing (race-safe: INSERT ... ON CONFLICT DO NOTHING on the partial
        unique index). `lock=False` for callers that lock several carts themselves in id order (merge).
        """
        await self.session.execute(
            insert(Cart)
            .values(id=uuid7(), customer_id=customer_id, status=CartStatus.ACTIVE, expires_at=expires_at, version=1)
            .on_conflict_do_nothing(
                index_elements=[Cart.customer_id],
                index_where=text("status = 'ACTIVE' AND customer_id IS NOT NULL"),
            )
        )
        cart = await self.active_for_customer(customer_id, for_update=lock)
        assert cart is not None  # noqa: S101 - inserted or already there
        return cart

    async def by_guest_hash(self, token_hash: str, *, for_update: bool = False) -> Cart | None:
        """PERF: uq_carts_guest_token_hash. Any status: the caller decides (ACTIVE for guest routes, MERGED: replay)."""
        stmt = select(Cart).where(Cart.guest_token_hash == token_hash)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.session.scalars(stmt)).one_or_none()

    async def lock_in_id_order(self, cart_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Cart]:
        """SAFETY: lock several carts in ascending id order (the documented order: no deadlock between mergers)."""
        stmt = (
            select(Cart)
            .where(Cart.id.in_(sorted(set(cart_ids))))
            .order_by(Cart.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {c.id: c for c in (await self.session.scalars(stmt)).all()}

    # ------------------------------------------------------------------ lines
    async def items(self, cart_id: uuid.UUID) -> dict[uuid.UUID, int]:
        """variant -> qty (PK range scan)."""
        rows = (
            await self.session.execute(select(CartItem.variant_id, CartItem.qty).where(CartItem.cart_id == cart_id))
        ).all()
        return {r.variant_id: int(r.qty) for r in rows}

    async def count_lines(self, cart_id: uuid.UUID) -> int:
        return int(await self.session.scalar(select(func.count()).where(CartItem.cart_id == cart_id)) or 0)

    async def upsert_add(self, cart_id: uuid.UUID, variant_id: uuid.UUID, qty: int, cap: int) -> int:
        """
        ONE atomic statement: add `qty` to the line (creating it), never above `cap`. Returns the new quantity.

        INSERT ... ON CONFLICT (cart_id, variant_id) DO UPDATE SET qty = LEAST(cart_items.qty + EXCLUDED.qty, cap)
        """
        base = insert(CartItem).values(cart_id=cart_id, variant_id=variant_id, qty=min(qty, cap))
        upsert = base.on_conflict_do_update(
            index_elements=[CartItem.cart_id, CartItem.variant_id],
            set_={"qty": func.least(CartItem.qty + base.excluded.qty, cap), "updated_at": func.now()},
        ).returning(CartItem.qty)
        return int((await self.session.execute(upsert)).scalar_one())

    async def set_qty(self, cart_id: uuid.UUID, variant_id: uuid.UUID, qty: int) -> bool:
        result = await self.session.execute(
            text("UPDATE cart_items SET qty = :q, updated_at = now() WHERE cart_id = :c AND variant_id = :v"),
            {"q": qty, "c": cart_id, "v": variant_id},
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def delete_item(self, cart_id: uuid.UUID, variant_id: uuid.UUID) -> bool:
        result = await self.session.execute(
            delete(CartItem).where(CartItem.cart_id == cart_id, CartItem.variant_id == variant_id)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def clear(self, cart_id: uuid.UUID) -> None:
        await self.session.execute(delete(CartItem).where(CartItem.cart_id == cart_id))

    async def lines(self, cart_id: uuid.UUID, outlet_id: uuid.UUID | None) -> list[LineView]:
        """
        Every line with availability at the cart's outlet, in insertion order. ONE statement for any number of lines
        (PK range on cart_items + PK lookups + the (outlet, variant) override probe).
        """
        o = OutletVariantOverride
        rows = (
            await self.session.execute(
                select(
                    CartItem.variant_id,
                    CartItem.qty,
                    ProductVariant.label,
                    ProductVariant.is_active,
                    Product.id.label("product_id"),
                    Product.name,
                    Product.status,
                    Product.deleted_at,
                    Category.is_active.label("category_active"),
                    o.is_available,
                    (combo_blocked(Product.id, outlet_id) if outlet_id is not None else literal(False)).label(
                        "combo_blocked"
                    ),
                    (cart_short(outlet_id, cart_id) if outlet_id is not None else literal(False)).label("out_of_stock"),
                )
                .join(ProductVariant, ProductVariant.id == CartItem.variant_id)
                .join(Product, Product.id == ProductVariant.product_id)
                .join(Category, Category.id == Product.category_id)
                .outerjoin(
                    o,
                    and_(o.variant_id == CartItem.variant_id, o.outlet_id == outlet_id)
                    if outlet_id is not None
                    else literal(False),
                )
                .where(CartItem.cart_id == cart_id)
                .order_by(CartItem.created_at, CartItem.variant_id)
            )
        ).all()
        out: list[LineView] = []
        for r in rows:
            reason = unavailable_reason(r)
            out.append(LineView(r.variant_id, r.product_id, r.name, r.label, int(r.qty), reason is None, reason))
        return out

    async def orderable(
        self, outlet_id: uuid.UUID, variant_id: uuid.UUID, cart_id: uuid.UUID | None = None
    ) -> Orderable:
        """
        Add-time check, one statement: outlet is ACTIVE, why the variant cannot be ordered there (or None), how many
        units the outlet can make now (None = untracked; the shared rule variant_portions, 8c-3a) and how many the
        cart's line already has. A combo needs every component orderable here (catalog.availability.combo_blocked).
        """
        o = OutletVariantOverride
        row = (
            await self.session.execute(
                select(
                    Outlet.id,
                    ProductVariant.id.label("variant_id"),
                    ProductVariant.is_active,
                    Product.status,
                    Product.deleted_at,
                    Category.is_active.label("category_active"),
                    o.is_available,
                    combo_blocked(Product.id, outlet_id).label("combo_blocked"),
                    portions_of(outlet_id, variant_id).label("portions"),
                    (
                        select(CartItem.qty)
                        .where(CartItem.cart_id == cart_id, CartItem.variant_id == variant_id)
                        .scalar_subquery()
                        if cart_id is not None
                        else literal(None)
                    ).label("in_cart"),
                )
                .select_from(Outlet)
                .outerjoin(ProductVariant, ProductVariant.id == variant_id)
                .outerjoin(Product, Product.id == ProductVariant.product_id)
                .outerjoin(Category, Category.id == Product.category_id)
                .outerjoin(o, and_(o.variant_id == variant_id, o.outlet_id == outlet_id))
                .where(Outlet.id == outlet_id, Outlet.status == OutletStatus.ACTIVE, Outlet.deleted_at.is_(None))
            )
        ).first()
        if row is None:
            return Orderable(False, None, None, 0)
        if row.variant_id is None:
            return Orderable(True, LineUnavailableReason.NOT_PUBLISHED, None, 0)
        portions = None if row.portions is None else int(row.portions)
        return Orderable(True, unavailable_reason(row), portions, int(row.in_cart or 0))

    # ------------------------------------------------------------------ account deletion
    async def delete_customer_carts(self, customer_id: uuid.UUID) -> int:
        """Lock the customer's ACTIVE carts in id order, then delete them (lines cascade). Caller holds the customer
        lock (lock order: customer -> carts)."""
        ids = (
            await self.session.scalars(
                select(Cart.id)
                .where(Cart.customer_id == customer_id, Cart.status == CartStatus.ACTIVE)
                .order_by(Cart.id)
                .with_for_update()
            )
        ).all()
        if ids:
            await self.session.execute(delete(Cart).where(Cart.id.in_(ids)))
        return len(ids)
