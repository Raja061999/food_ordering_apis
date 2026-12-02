"""
PURPOSE:    The pricing INPUT: everything that decides an amount, read once by the loader and frozen. The engine never
            looks anything up; same snapshot -> same breakdown -> same pricing_hash.
LAYER:      pricing (domain, pure)
DEPENDS ON: static_data.pricing, coupons.engine (CouponRule, CustomerContext)
USED BY:    pricing.calculators, pricing.hashing, modules.cart.pricing_loader, tests (golden carts, Hypothesis)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from app.common.static_data.pricing import PlaceOfSupplyRule, TaxMode, ThresholdBase
from app.modules.coupons.engine import CouponRule, CustomerContext, EvaluationMode


@dataclass(frozen=True, slots=True)
class LineInput:
    """One cart line as priced: server price, its GST slab (None = no tax config -> TAX_CONFIG_MISSING)."""

    line_no: int
    variant_id: uuid.UUID
    product_id: uuid.UUID
    category_ids: frozenset[uuid.UUID]  # product category + ancestors (coupon scopes)
    name: str
    label: str
    qty: int
    unit_price_paise: int
    tax_rate_bps: int | None
    hsn: str | None
    available: bool = True
    unavailable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class FeeConfig:
    """A fee's GST config: its own slab and SAC, rounded on its own line (None rate = TAX_CONFIG_MISSING)."""

    rate_bps: int | None
    sac: str | None


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """Where the order goes. No address: no fee, NO_ADDRESS. Outside every zone: NOT_SERVICEABLE."""

    has_address: bool
    serviceable: bool
    zone_fee_paise: int = 0
    zone_min_order_paise: int = 0
    destination_state: str | None = None
    # which zone priced the fee: recorded on the order (5c keeps the fee while the destination stays in it); not
    # hashed (the fee and minimum it decides are)
    zone_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class CouponInput:
    """The coupon attached to the cart (re-evaluated on every pricing call; never trusted from an earlier one)."""

    rule: CouponRule
    customer: CustomerContext
    max_coupons: int = 1
    mode: EvaluationMode = EvaluationMode.CHECKOUT  # POST_REDEMPTION: an order modify re-checks its own coupon (5c)


@dataclass(frozen=True, slots=True)
class PricingSnapshot:
    """Every input that decides an amount. Immutable; tuples only."""

    outlet_id: uuid.UUID
    outlet_state: str | None  # GST state of the outlet (GSTIN prefix); None -> TAX_CONFIG_MISSING
    outlet_gstin: str | None
    outlet_open: bool
    now: datetime  # DB clock
    lines: tuple[LineInput, ...]
    tax_mode: TaxMode
    place_rule: PlaceOfSupplyRule
    packaging_fee_paise: int
    packaging: FeeConfig
    delivery_fee: FeeConfig
    delivery: DeliveryContext
    free_delivery_threshold_paise: int  # 0 = none
    min_order_base: ThresholdBase
    free_delivery_base: ThresholdBase
    rounding: str  # coupon rounding strategy NAME, chosen once per request by the flag
    coupon: CouponInput | None = None
