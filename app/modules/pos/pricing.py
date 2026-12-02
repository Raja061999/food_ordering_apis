"""
PURPOSE:    Price a POS bill with the SAME pricing engine as an online cart (7c-1, ADR 0031): the lines' prices,
            availability and GST come from the cart's line loader (one batched statement, the outlet's overrides
            included); a counter sale has no delivery fee or minimum, the outlet's own state is the place of supply
            (intra-state GST), packaging only for TAKEAWAY. A cashier's discount is a one-off PERCENT rule run through
            the coupon engine (allocation across lines, GST after the discount), never a coupons row.
LAYER:      modules / pos (pricing I/O -> pure engine)
DEPENDS ON: cart.pricing_loader (lines), pricing (engine, snapshot), coupons.engine, outlets.models
USED BY:    pos.service (bill views, send to kitchen)
PERF: 3 statements whatever the bill size: the DB clock + the outlet row, the lines (batched), nothing else.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.catalog import OutletStatus
from app.common.static_data.pos import POS_DISCOUNT_CODE, Fulfilment
from app.core.config import Settings
from app.modules.cart.pricing_loader import CartPricingLoader
from app.modules.coupons.engine import CouponRule, CustomerContext, HalfUpRounding
from app.modules.outlets.models import Outlet
from app.modules.pos.models import PosBill, PosBillLine
from app.pricing.breakdown import PriceBreakdown
from app.pricing.engine import PricingEngine
from app.pricing.snapshot import CouponInput, DeliveryContext, FeeConfig, LineInput, PricingSnapshot

ENGINE = PricingEngine()
ROUNDING = HalfUpRounding.name


@dataclass(frozen=True, slots=True)
class PricedBill:
    breakdown: PriceBreakdown
    line_nos: tuple[int, ...]  # the bill line behind each priced line (priced line n -> line_nos[n - 1])
    outlet_gstin: str | None
    outlet_state: str | None
    now: datetime


def discount_rule(bill_id: uuid.UUID, percent_bps: int, now: datetime) -> CouponRule:
    """The cashier's discount as a one-off rule: no limits, no scopes, valid now (never stored as a coupon)."""
    return CouponRule(
        id=bill_id,
        code=POS_DISCOUNT_CODE,
        type="PERCENT",
        status="ACTIVE",
        valid_from=now - timedelta(days=1),
        valid_to=now + timedelta(days=1),
        created_at=now - timedelta(days=1),
        percent_bps=percent_bps,
    )


async def price_bill(
    session: AsyncSession, settings: Settings, bill: PosBill, lines: Sequence[PosBillLine]
) -> PricedBill:
    row = (
        await session.execute(
            select(Outlet.state_code, Outlet.gstin, Outlet.status, Outlet.deleted_at, func.now()).where(
                Outlet.id == bill.outlet_id
            )
        )
    ).one()
    state, gstin, status, deleted_at, now = row
    items = [(line.variant_id, line.qty) for line in lines]
    line_inputs = (await CartPricingLoader(session, settings).lines(bill.outlet_id, items))[0] if items else ()
    snapshot = counter_snapshot(
        settings,
        bill_id=bill.id,
        outlet_id=bill.outlet_id,
        outlet_state=state,
        outlet_gstin=gstin,
        outlet_active=status == OutletStatus.ACTIVE and deleted_at is None,
        now=now,
        lines=line_inputs,
        fulfilment=Fulfilment(bill.fulfilment),
        discount_bps=bill.discount_bps,
    )
    return PricedBill(ENGINE.price(snapshot), tuple(line.line_no for line in lines), gstin, state, now)


def counter_snapshot(
    settings: Settings,
    *,
    bill_id: uuid.UUID,
    outlet_id: uuid.UUID,
    outlet_state: str | None,
    outlet_gstin: str | None,
    outlet_active: bool,
    now: datetime,
    lines: tuple[LineInput, ...],
    fulfilment: Fulfilment,
    discount_bps: int,
) -> PricingSnapshot:
    """PURE (property-tested): the pricing inputs of a counter sale."""
    s = settings
    coupon = None
    if discount_bps > 0:
        coupon = CouponInput(discount_rule(bill_id, discount_bps, now), CustomerContext(customer_id=None))
    return PricingSnapshot(
        outlet_id=outlet_id,
        outlet_state=outlet_state,
        outlet_gstin=outlet_gstin,
        # the counter is open while staff are selling: only the outlet's own status counts, not its online hours
        outlet_open=outlet_active,
        now=now,
        lines=lines,
        tax_mode=s.TAX_MODE,
        place_rule=s.PLACE_OF_SUPPLY_RULE,
        packaging_fee_paise=s.PACKAGING_FEE_PAISE if fulfilment is Fulfilment.TAKEAWAY else 0,
        packaging=FeeConfig(s.PACKAGING_FEE_RATE_BPS, s.PACKAGING_FEE_SAC),
        delivery_fee=FeeConfig(s.DELIVERY_FEE_RATE_BPS, s.DELIVERY_FEE_SAC),
        # a counter sale: "delivered" where it is sold (no fee, no minimum, the outlet's state = place of supply)
        delivery=DeliveryContext(has_address=True, serviceable=True, destination_state=outlet_state),
        free_delivery_threshold_paise=0,
        min_order_base=s.MIN_ORDER_BASE,
        free_delivery_base=s.FREE_DELIVERY_BASE,
        rounding=ROUNDING,
        coupon=coupon,
    )
