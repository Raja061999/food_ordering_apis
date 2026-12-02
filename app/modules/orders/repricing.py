"""
PURPOSE:    The I/O half of an order modify's price (5c, ADR 0024 "price lock"): reads what decides the new amounts and
            hands the SAME pure PricingEngine a frozen PricingSnapshot, with the locked parts already in it (so the
            engine stays pure and pricing_hash covers them).
              (1) today's price / availability / tax of every requested line (the cart loader's statement 2)
              (2) the destination and the delivery zone covering it                (one statement)
              (3) the order's coupon + its scopes (only with a coupon that is kept)  (two PK / index reads)
LAYER:      modules / orders (persistence -> domain)
DEPENDS ON: cart.pricing_loader (lines), coupons (repository, engine), pricing (snapshot, engine), orders.models
USED BY:    orders.changes (preview / modify)

PRICE LOCK (a product policy, ADR 0024):
  - A line whose variant AND quantity are unchanged keeps its SOLD unit price, tax rate, HSN, name and label (from
    order_items). A new line, or a line whose quantity changed, is priced whole at today's catalog price.
  - The rounding strategy recorded on the order is reused; the feature flag is NEVER re-evaluated here.
  - The delivery fee (and the zone minimum) stay as placed while the destination is still in the zone that priced
    them; another zone (or an unserviceable point) prices it again. The place of supply follows the address.
  - The packaging fee stays as placed (its gross from the order's breakdown).
  - Availability is re-checked for EVERY line (the order is fulfilled from now): an unavailable untouched line
    blocks the modify, flagged like in the cart (UNAVAILABLE_ITEM with its variant id).
  - The outlet's opening hours are not re-checked: the order is already accepted into its queue (Phase 7 decides).
  - The coupon is re-checked in POST_REDEMPTION mode (cart-dependent rules only, see coupons.engine).
SAFETY: a new address is matched with its OWNER (IDOR -> 404); its point never leaves SQL (PII).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.pricing import TaxMode
from app.core.config import Settings
from app.modules.cart.pricing_loader import AddressNotFoundError, CartPricingLoader
from app.modules.coupons.engine import CustomerContext, EvaluationMode
from app.modules.coupons.models import Coupon
from app.modules.coupons.repository import CouponRepository, to_rule
from app.modules.orders.models import Order, OrderItem
from app.pricing.breakdown import PriceBreakdown
from app.pricing.engine import PricingEngine
from app.pricing.snapshot import CouponInput, DeliveryContext, FeeConfig, LineInput, PricingSnapshot

# (2a) the order's own destination (address unchanged): the zone covering its SNAPSHOT point (not the address row,
# which may have been edited since). PERF: orders PK; ix_delivery_zones_outlet_id + ST_Covers on one outlet's zones.
_ZONE_FOR_ORDER = text(
    """
    SELECT z.id AS zone_id, z.fee_paise, z.min_order_paise
      FROM orders o
      LEFT JOIN LATERAL (
            SELECT z.id, z.fee_paise, z.min_order_paise FROM delivery_zones z
             WHERE z.outlet_id = o.outlet_id AND z.is_active AND ST_Covers(z.area, o.delivery_location)
             ORDER BY z.eta_minutes, z.fee_paise, z.id LIMIT 1) z ON true
     WHERE o.id = :order
    """
).bindparams(bindparam("order", type_=Uuid()))

# (2b) a NEW address: owner-checked, live; its text for the snapshot and the zone covering it (same choice rule as
# the cart: fastest, then cheapest). PERF: customer_addresses PK; ix_delivery_zones_outlet_id + ST_Covers.
_ZONE_FOR_ADDRESS = text(
    """
    SELECT a.id, a.label, a.line1, a.line2, a.landmark, a.city, a.pincode, a.state_code,
           z.id AS zone_id, z.fee_paise, z.min_order_paise
      FROM customer_addresses a
      LEFT JOIN LATERAL (
            SELECT z.id, z.fee_paise, z.min_order_paise FROM delivery_zones z
             WHERE z.outlet_id = :outlet AND z.is_active AND ST_Covers(z.area, a.location)
             ORDER BY z.eta_minutes, z.fee_paise, z.id LIMIT 1) z ON true
     WHERE a.id = :address AND a.customer_id = :customer AND a.deleted_at IS NULL
    """
).bindparams(bindparam("address", type_=Uuid()), bindparam("customer", type_=Uuid()), bindparam("outlet", type_=Uuid()))


@dataclass(frozen=True, slots=True)
class ModifyInput:
    """The FULL desired state (replace semantics): lines in display order + the delivery address."""

    lines: tuple[tuple[uuid.UUID, int], ...]
    address_id: uuid.UUID
    drop_coupon: bool = False


@dataclass(frozen=True, slots=True)
class Destination:
    """Where the modified order goes. `address` is the snapshot text (None = unchanged: keep the order's)."""

    address_id: uuid.UUID
    changed: bool
    address: dict[str, Any] | None
    zone_id: uuid.UUID | None
    fee_locked: bool


@dataclass(frozen=True, slots=True)
class Repriced:
    snapshot: PricingSnapshot
    breakdown: PriceBreakdown
    destination: Destination
    coupon_kept: bool  # the order had a coupon and the request did not drop it

    def without_coupon(self) -> Repriced:
        """The same modify with the coupon dropped (what COUPON_NO_LONGER_APPLIES offers instead)."""
        snap = dataclasses.replace(self.snapshot, coupon=None)
        return Repriced(snap, PricingEngine().price(snap), self.destination, coupon_kept=False)


def order_address_id(order: Order) -> uuid.UUID | None:
    raw = (order.address or {}).get("id")  # online orders only (a POS order is never customer-modified)
    return uuid.UUID(str(raw)) if raw else None


def same_lines(items: Sequence[OrderItem], lines: Sequence[tuple[uuid.UUID, int]]) -> bool:
    """Same variants with the same quantities, in the same order (replace semantics: order is part of the state)."""
    return [(i.variant_id, i.qty) for i in items] == list(lines)


class OrderRepricer:
    """Builds the modify's PricingSnapshot (see module docstring) and prices it with the shared engine."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    async def price(self, order: Order, items: Sequence[OrderItem], req: ModifyInput, now: datetime) -> Repriced:
        lines = await self._lines(order, items, req.lines)
        destination, delivery = await self._destination(order, req.address_id)
        coupon_kept = order.coupon_id is not None and not req.drop_coupon
        coupon = await self._coupon(order) if coupon_kept else None
        s = self.settings
        fees = {f["kind"]: f for f in order.breakdown.get("fees", [])}
        packaging_gross = int(fees["PACKAGING"]["gross_paise"]) if "PACKAGING" in fees else s.PACKAGING_FEE_PAISE
        snapshot = PricingSnapshot(
            outlet_id=order.outlet_id,
            outlet_state=order.outlet_state,  # the invoice stays the outlet's that accepted the order
            outlet_gstin=order.outlet_gstin,
            outlet_open=True,  # accepted already: the outlet's queue decides (Phase 7), not its hours
            now=now,
            lines=lines,
            tax_mode=TaxMode(order.tax_mode),
            place_rule=s.PLACE_OF_SUPPLY_RULE,
            packaging_fee_paise=packaging_gross,
            packaging=FeeConfig(s.PACKAGING_FEE_RATE_BPS, s.PACKAGING_FEE_SAC),
            delivery_fee=FeeConfig(s.DELIVERY_FEE_RATE_BPS, s.DELIVERY_FEE_SAC),
            delivery=delivery,
            free_delivery_threshold_paise=s.FREE_DELIVERY_THRESHOLD_PAISE,
            min_order_base=s.MIN_ORDER_BASE,
            free_delivery_base=s.FREE_DELIVERY_BASE,
            rounding=order.rounding_strategy,  # RULE: recorded at placement; the flag is never re-evaluated
            coupon=coupon,
        )
        return Repriced(snapshot, PricingEngine().price(snapshot), destination, coupon_kept)

    # (1)
    async def _lines(
        self, order: Order, items: Sequence[OrderItem], wanted: Sequence[tuple[uuid.UUID, int]]
    ) -> tuple[LineInput, ...]:
        today, _ = await CartPricingLoader(self.session, self.settings).lines(order.outlet_id, wanted)
        sold = {i.variant_id: i for i in items}
        locked: list[LineInput] = []
        for current in today:
            old = sold.get(current.variant_id)
            line = current
            if old is not None and old.qty == current.qty:
                # RULE (price lock): untouched line = the SOLD price, tax rate and labels; availability stays today's
                line = dataclasses.replace(
                    current,
                    unit_price_paise=old.unit_price_paise,
                    tax_rate_bps=old.tax_rate_bps,
                    hsn=old.hsn,
                    name=old.name,
                    label=old.label,
                )
            locked.append(line)
        return tuple(locked)

    # (2)
    async def _destination(self, order: Order, address_id: uuid.UUID) -> tuple[Destination, DeliveryContext]:
        unchanged = address_id == order_address_id(order)
        row: Row[Any] | None
        if unchanged:
            row = (await self.session.execute(_ZONE_FOR_ORDER, {"order": order.id})).one()
            address = None
            state = str((order.address or {}).get("state_code") or order.place_of_supply_state)
        else:
            row = (
                await self.session.execute(
                    _ZONE_FOR_ADDRESS,
                    {"address": address_id, "customer": order.customer_id, "outlet": order.outlet_id},
                )
            ).one_or_none()
            if row is None:
                raise AddressNotFoundError()  # not yours / deleted / unknown: indistinguishable (IDOR)
            address = {
                "id": str(row.id),
                "label": row.label,
                "line1": row.line1,
                "line2": row.line2,
                "landmark": row.landmark,
                "city": row.city,
                "pincode": row.pincode,
                "state_code": row.state_code,
            }
            state = row.state_code
        zone_id: uuid.UUID | None = row.zone_id
        # the fee is locked while the destination stays in the zone that priced it; an order placed before 5c has no
        # recorded zone: its fee is locked while its address is unchanged and still serviceable
        same_zone = zone_id is not None and (
            zone_id == order.delivery_zone_id or (order.delivery_zone_id is None and unchanged)
        )
        if same_zone and order.zone_fee_paise is not None:
            fee, minimum = order.zone_fee_paise, order.zone_min_order_paise or 0
        else:
            fee, minimum = int(row.fee_paise or 0), int(row.min_order_paise or 0)
        delivery = DeliveryContext(
            has_address=True,
            serviceable=zone_id is not None,
            zone_fee_paise=fee,
            zone_min_order_paise=minimum,
            destination_state=state,
            zone_id=zone_id,
        )
        return Destination(address_id, not unchanged, address, zone_id, same_zone), delivery

    # (3)
    async def _coupon(self, order: Order) -> CouponInput | None:
        assert order.coupon_id is not None  # noqa: S101
        coupon = await self.session.get(Coupon, order.coupon_id)
        if coupon is None:  # pragma: no cover - FK RESTRICT keeps the row (soft delete only)
            return None
        scopes = (await CouponRepository(self.session).scopes_for([coupon.id])).get(coupon.id, [])
        # POST_REDEMPTION: status / validity / limits / allowlist / first-order are NOT re-checked (the order's own
        # redemption already passed them and still counts), so the customer context carries nothing they need
        return CouponInput(
            to_rule(coupon, scopes),
            CustomerContext(order.customer_id),
            self.settings.COUPON_MAX_PER_CART,
            mode=EvaluationMode.POST_REDEMPTION,
        )
