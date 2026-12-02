"""
PURPOSE:    The I/O half of the priced cart (5a-2): reads every amount-deciding input in a FIXED number of statements
            and hands the pure PricingEngine a frozen PricingSnapshot. Never prices from a cache.
              (1) cart + its items (ordered) + the attached coupon row          -- load_cart
              (2) every line's price / availability / tax class / category ancestry, batched -- _lines
              (3) outlet config + weekly windows + nearby holidays + the address + the covering zone -- _outlet
              (4) coupon scopes + allowlist + usage incl. linked identities     -- CartCouponLoader (only with a coupon)
            The count does not depend on the number of lines (1 line or 30 lines of different products, categories
            and overrides: the same statements).
LAYER:      modules / cart (persistence -> domain)
DEPENDS ON: SQLAlchemy, cart / coupons / catalog models, pricing.snapshot, outlets.hours, static_data
USED BY:    modules.cart.service (view), checkout.facade, orders.repricing (5c: `lines`)

SAFETY: the address is matched with its OWNER (another customer's address id = not found -> 404, IDOR). The address
        location never leaves SQL (no float bound or returned: coordinates are PII).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import ARRAY, Boolean, Integer, Uuid, bindparam, func, literal_column, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.cart import CartStatus
from app.common.static_data.catalog import OutletStatus
from app.common.static_data.tax_slabs import TAX_RULES, ItemTaxClass
from app.core.config import Settings
from app.modules.cart.models import Cart, CartItem
from app.modules.cart.repository import LineView, unavailable_reason
from app.modules.coupons.engine import CouponRule, CustomerContext, OrderHistoryProvider
from app.modules.coupons.models import Coupon
from app.modules.coupons.repository import to_rule
from app.modules.inventory.availability import CART_SHORT_SQL
from app.modules.orders.ports import OrderHistory
from app.modules.outlets.hours import Window, is_open_now
from app.pricing.snapshot import CouponInput, DeliveryContext, FeeConfig, LineInput, PricingSnapshot

NIL_UUID = uuid.UUID(int=0)


class UnknownVariantError(LookupError):
    """A requested variant id does not exist (5c modify body; a cart line always exists: FK)."""

    def __init__(self, variant_id: uuid.UUID) -> None:
        super().__init__(str(variant_id))
        self.variant_id = variant_id


class AddressNotFoundError(LookupError):
    """address_id is not one of the caller's live addresses (the service answers 404)."""


@dataclass(frozen=True, slots=True)
class LoadedCart:
    cart: Cart | None
    coupon: Coupon | None
    items: list[tuple[uuid.UUID, int]]
    db_now: datetime


@dataclass(frozen=True, slots=True)
class OutletContext:
    state_code: str | None
    gstin: str | None
    open_now: bool
    address_id: uuid.UUID | None
    delivery: DeliveryContext


@dataclass(frozen=True, slots=True)
class LoadedPricing:
    cart: Cart
    lines: list[LineView]
    snapshot: PricingSnapshot
    address_id: uuid.UUID | None


# (2) prices + availability + tax + category ancestry for ALL lines in one statement.
# PERF: product_variants PK (= ANY), products PK, categories PK, uq_outlet_variant_overrides (outlet_id, variant_id),
#       combo_items PK (combo_product_id leading) for combos only,
#       the recursive ancestry walks categories PK (depth bounded at 32).
_LINES = text(
    """
    WITH RECURSIVE v AS (
        SELECT pv.id AS variant_id, pv.product_id, pv.label, pv.is_active, pv.price_paise,
               p.name, p.status, p.deleted_at, p.tax_class, p.hsn_code, p.category_id,
               c.is_active AS category_active, o.price_paise AS override_price, o.is_available,
               -- a COMBO is one line (own variant, price, slab) but needs every component orderable here: the
               -- catalog's rule (read_repository.combo_blocked), so the cart never sells what the menu hides
               p.kind = 'COMBO' AND EXISTS (
                   SELECT 1 FROM combo_items ci
                     JOIN product_variants cv ON cv.id = ci.variant_id
                     JOIN products cp ON cp.id = cv.product_id
                     LEFT JOIN outlet_variant_overrides co ON co.variant_id = cv.id AND co.outlet_id = :outlet
                    WHERE ci.combo_product_id = p.id
                      AND (NOT cv.is_active OR co.is_available IS FALSE OR cp.status <> 'PUBLISHED'
                           OR cp.deleted_at IS NOT NULL)) AS combo_blocked,
               -- 8c-3a: THE shared stock rule over the WHOLE cart (cart_shortage: what checkout's hold refuses)
               (CAST(:stock AS boolean) AND STOCK_SHORT) AS out_of_stock
          FROM product_variants pv
          JOIN products p ON p.id = pv.product_id
          JOIN categories c ON c.id = p.category_id
          LEFT JOIN outlet_variant_overrides o ON o.variant_id = pv.id AND o.outlet_id = :outlet
         WHERE pv.id = ANY(:ids)
    ), up AS (
        SELECT c.id AS leaf, c.id AS node, c.parent_id, 1 AS d
          FROM categories c WHERE c.id IN (SELECT category_id FROM v)
        UNION ALL
        SELECT up.leaf, p.id, p.parent_id, up.d + 1
          FROM up JOIN categories p ON p.id = up.parent_id
         WHERE up.d < 32
    )
    SELECT v.*, (SELECT array_agg(up.node) FROM up WHERE up.leaf = v.category_id) AS ancestry
      FROM v
    """.replace("STOCK_SHORT", CART_SHORT_SQL)
).bindparams(
    bindparam("ids", type_=ARRAY(Uuid())),
    bindparam("qtys", type_=ARRAY(Integer())),
    bindparam("outlet", type_=Uuid()),
    bindparam("stock", type_=Boolean()),
)

# (3) outlet + windows + holidays (local yesterday / today) + the address (given or default) + the covering zone.
# The zone choice matches validate's (fastest, then cheapest). PERF: outlets PK; uq_outlet_timings_window and
# uq_outlet_holidays_day (outlet_id leading); ix_customer_addresses_* (customer_id leading) / PK;
# ix_delivery_zones_outlet_id + ST_Covers on the few zones of ONE outlet.
_OUTLET = """
    SELECT o.state_code, o.gstin, o.timezone, o.is_open, o.status, o.deleted_at IS NOT NULL AS deleted,
           (SELECT coalesce(json_agg(json_build_array(t.weekday, t.opens_at, t.closes_at)), '[]'::json)
              FROM outlet_timings t WHERE t.outlet_id = o.id) AS timings,
           (SELECT coalesce(array_agg(h.day), '{{}}'::date[]) FROM outlet_holidays h
             WHERE h.outlet_id = o.id
               AND h.day BETWEEN (now() AT TIME ZONE o.timezone)::date - 1 AND (now() AT TIME ZONE o.timezone)::date)
             AS holidays,
           a.id AS address_id, a.state_code AS address_state,
           z.id AS zone_id, z.fee_paise, z.min_order_paise
      FROM outlets o
      LEFT JOIN LATERAL (
            SELECT ca.id, ca.state_code, ca.location FROM customer_addresses ca
             WHERE ca.customer_id = :customer AND ca.deleted_at IS NULL AND {address_filter}
             LIMIT 1) a ON true
      LEFT JOIN LATERAL (
            SELECT z.id, z.fee_paise, z.min_order_paise FROM delivery_zones z
             WHERE z.outlet_id = o.id AND z.is_active AND ST_Covers(z.area, a.location)
             ORDER BY z.eta_minutes, z.fee_paise, z.id LIMIT 1) z ON true
     WHERE o.id = :outlet
"""
_OUTLET_GIVEN = text(_OUTLET.format(address_filter="ca.id = :address")).bindparams(
    bindparam("customer", type_=Uuid()), bindparam("outlet", type_=Uuid()), bindparam("address", type_=Uuid())
)
_OUTLET_DEFAULT = text(_OUTLET.format(address_filter="ca.is_default")).bindparams(
    bindparam("customer", type_=Uuid()), bindparam("outlet", type_=Uuid())
)

# (4) the attached coupon's scopes, allowlist and per-user uses (customer + linked deleted accounts), ONE statement.
# Same counting rules as validate's _CUSTOMER_USAGE (parity test). PERF: uq_coupon_scopes_target,
# coupon_customers PK, ix_coupon_redemptions_customer_active, customers PK.
_CART_COUPON = text(
    """
    WITH me AS (
        SELECT array_prepend(CAST(:customer AS uuid),
                             coalesce((SELECT linked_customer_ids FROM customers WHERE id = :customer), '{}'::uuid[]))
               AS ids
    )
    SELECT (SELECT coalesce(json_agg(json_build_array(s.scope_type, s.target_id)), '[]'::json)
              FROM coupon_scopes s WHERE s.coupon_id = :coupon) AS scopes,
           EXISTS (SELECT 1 FROM coupon_customers cc WHERE cc.coupon_id = :coupon AND cc.customer_id = :customer)
             AS allowlisted,
           (SELECT count(*) FROM coupon_redemptions r
             WHERE r.coupon_id = :coupon AND r.customer_id = ANY(me.ids)
               AND r.state IN ('RESERVED', 'REDEEMED')
               AND (r.state = 'REDEEMED' OR r.expires_at > now())) AS uses,
           me.ids
      FROM me
    """
).bindparams(bindparam("customer", type_=Uuid()), bindparam("coupon", type_=Uuid()))


class CartCouponLoader:
    """
    The attached coupon's engine inputs for the priced cart: (CouponRule, CustomerContext). A separate loader from
    validate's (which looks coupons up BY CODE for any number of codes) feeding the SAME CouponEngine; the parity
    test proves both build identical inputs and results.
    """

    def __init__(self, session: AsyncSession, history: OrderHistoryProvider | None = None) -> None:
        self.session = session
        self.history: OrderHistoryProvider = history or OrderHistory(session)  # 5b: real prior orders

    async def load(self, coupon: Coupon, customer_id: uuid.UUID) -> tuple[CouponRule, CustomerContext]:
        row = (await self.session.execute(_CART_COUPON, {"customer": customer_id, "coupon": coupon.id})).one()
        scopes = [(kind, uuid.UUID(target)) for kind, target in row.scopes]
        rule = to_rule(coupon, scopes)
        if coupon.deleted_at is not None:
            rule = dataclasses.replace(rule, status="DELETED")  # stays attached; the engine answers INACTIVE (masked)
        identity = tuple(row.ids)
        customer = CustomerContext(
            customer_id,
            frozenset({coupon.id}) if row.allowlisted else frozenset(),
            {coupon.id: int(row.uses)} if row.uses else {},
            await self.history.prior_orders(identity),
        )
        return rule, customer


class CartPricingLoader:
    """Loads a PricingSnapshot for one cart (see module docstring for the statement budget)."""

    def __init__(self, session: AsyncSession, settings: Settings, history: OrderHistoryProvider | None = None) -> None:
        self.session = session
        self.settings = settings
        self.history = history

    # (1)
    async def load_cart(self, *, customer_id: uuid.UUID | None, guest_hash: str | None) -> LoadedCart | None:
        """The owner's ACTIVE cart + ordered items + the attached coupon row + the DB clock: ONE statement.
        PERF: uq_carts_active_customer / uq_carts_guest_token_hash; cart_items PK range; coupons PK."""
        items = (
            select(
                func.coalesce(
                    func.json_agg(
                        aggregate_order_by(
                            func.json_build_array(CartItem.variant_id, CartItem.qty),
                            CartItem.created_at,
                            CartItem.variant_id,
                        )
                    ),
                    literal_column("'[]'::json"),
                )
            )
            .where(CartItem.cart_id == Cart.id)
            .scalar_subquery()
        )
        owner = Cart.customer_id == customer_id if customer_id is not None else Cart.guest_token_hash == guest_hash
        stmt = (
            select(Cart, Coupon, items, func.now())
            .outerjoin(Coupon, Coupon.id == Cart.applied_coupon_id)
            .where(owner, Cart.status == CartStatus.ACTIVE)
        )
        row = (await self.session.execute(stmt)).first()
        if row is None:
            return None
        cart, coupon, raw_items, db_now = row
        return LoadedCart(cart, coupon, [(uuid.UUID(v), int(q)) for v, q in raw_items], db_now)

    async def load(
        self,
        loaded: LoadedCart,
        *,
        customer_id: uuid.UUID | None,
        address_id: uuid.UUID | None,
        rounding: str,
    ) -> LoadedPricing | None:
        """Statements (2) (3) (4) for a cart bound to an outlet; None when there is nothing to price."""
        cart = loaded.cart
        if cart is None or cart.outlet_id is None or not loaded.items:
            return None
        lines, line_views = await self._lines(cart.outlet_id, loaded.items)
        outlet = await self._outlet(cart.outlet_id, customer_id, address_id, loaded.db_now)
        coupon_input = None
        if loaded.coupon is not None and customer_id is not None:
            rule, customer = await CartCouponLoader(self.session, self.history).load(loaded.coupon, customer_id)
            coupon_input = CouponInput(rule, customer, self.settings.COUPON_MAX_PER_CART)
        s = self.settings
        snapshot = PricingSnapshot(
            outlet_id=cart.outlet_id,
            outlet_state=outlet.state_code,
            outlet_gstin=outlet.gstin,
            outlet_open=outlet.open_now,
            now=loaded.db_now,
            lines=lines,
            tax_mode=s.TAX_MODE,
            place_rule=s.PLACE_OF_SUPPLY_RULE,
            packaging_fee_paise=s.PACKAGING_FEE_PAISE,
            packaging=FeeConfig(s.PACKAGING_FEE_RATE_BPS, s.PACKAGING_FEE_SAC),
            delivery_fee=FeeConfig(s.DELIVERY_FEE_RATE_BPS, s.DELIVERY_FEE_SAC),
            delivery=outlet.delivery,
            free_delivery_threshold_paise=s.FREE_DELIVERY_THRESHOLD_PAISE,
            min_order_base=s.MIN_ORDER_BASE,
            free_delivery_base=s.FREE_DELIVERY_BASE,
            rounding=rounding,
            coupon=coupon_input,
        )
        return LoadedPricing(cart, line_views, snapshot, outlet.address_id)

    async def lines(
        self, outlet_id: uuid.UUID, items: Sequence[tuple[uuid.UUID, int]]
    ) -> tuple[tuple[LineInput, ...], list[LineView]]:
        """
        Statement (2) alone: today's price / availability / tax of `items` (5c: an order modify re-reads them).
        Stock is NOT judged here: the order's own hold already counts as reserved, so the hold's replace (which checks
        only increases, under the locks) is the stock decision of a modify (8c-3a).
        """
        return await self._lines(outlet_id, items, stock=False)

    # (2)
    async def _lines(
        self, outlet_id: uuid.UUID, items: Sequence[tuple[uuid.UUID, int]], *, stock: bool = True
    ) -> tuple[tuple[LineInput, ...], list[LineView]]:
        params = {"ids": [v for v, _ in items], "qtys": [q for _, q in items], "outlet": outlet_id, "stock": stock}
        rows = {r.variant_id: r for r in (await self.session.execute(_LINES, params)).all()}
        lines: list[LineInput] = []
        views: list[LineView] = []
        for line_no, (variant_id, qty) in enumerate(items, start=1):
            r = rows.get(variant_id)  # cart_items.variant_id is a FK; an order modify body is client input
            if r is None:
                raise UnknownVariantError(variant_id)
            reason = unavailable_reason(r)  # the cart's shared rule (add time / line view / here)
            rule = TAX_RULES.get(ItemTaxClass(r.tax_class)) if r.tax_class in ItemTaxClass else None
            lines.append(
                LineInput(
                    line_no=line_no,
                    variant_id=variant_id,
                    product_id=r.product_id,
                    category_ids=frozenset(r.ancestry or ()),
                    name=r.name,
                    label=r.label,
                    qty=qty,
                    unit_price_paise=int(r.override_price if r.override_price is not None else r.price_paise),
                    tax_rate_bps=int(rule.slab) if rule is not None else None,
                    hsn=r.hsn_code,
                    available=reason is None,
                    unavailable_reason=str(reason) if reason else None,
                )
            )
            views.append(LineView(variant_id, r.product_id, r.name, r.label, qty, reason is None, reason))
        return tuple(lines), views

    # (3)
    async def _outlet(
        self, outlet_id: uuid.UUID, customer_id: uuid.UUID | None, address_id: uuid.UUID | None, now: datetime
    ) -> OutletContext:
        params: dict[str, Any] = {"customer": customer_id or NIL_UUID, "outlet": outlet_id}
        if address_id is not None:
            params["address"] = address_id
        row = (await self.session.execute(_OUTLET_GIVEN if address_id else _OUTLET_DEFAULT, params)).one()
        if address_id is not None and row.address_id is None:
            raise AddressNotFoundError()  # not yours / deleted / unknown: indistinguishable (IDOR)
        open_now = is_open_now(
            now_utc=now,
            timezone=row.timezone,
            manual_open=row.is_open,
            active=row.status == OutletStatus.ACTIVE and not row.deleted,
            windows=[Window(int(d), time.fromisoformat(o), time.fromisoformat(c)) for d, o, c in row.timings],
            holidays=[d if isinstance(d, date) else date.fromisoformat(d) for d in row.holidays],
        )
        has_address = row.address_id is not None
        delivery = DeliveryContext(
            has_address=has_address,
            serviceable=row.zone_id is not None,
            zone_fee_paise=int(row.fee_paise or 0),
            zone_min_order_paise=int(row.min_order_paise or 0),
            destination_state=row.address_state,
            zone_id=row.zone_id,
        )
        return OutletContext(row.state_code, row.gstin, open_now, row.address_id, delivery)
