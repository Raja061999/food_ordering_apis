"""
PURPOSE:    Snapshot / line / coupon factories for the pure pricing tests (golden carts, rules, Hypothesis, hash).
            Defaults: INCLUSIVE, DESTINATION, outlet and address in Karnataka (29), zone fee 4000, packaging 1000 at
            5 %, delivery at 5 %, free delivery from 49900 on the POST-discount subtotal, half_up coupon rounding.
LAYER:      tests
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.common.static_data.pricing import PlaceOfSupplyRule, TaxMode, ThresholdBase
from app.modules.coupons.engine import CouponRule, CustomerContext
from app.pricing.snapshot import CouponInput, DeliveryContext, FeeConfig, LineInput, PricingSnapshot

OUTLET = uuid.UUID("01900000-0000-7000-8000-000000000001")
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
SAC = "996331"


def vid(n: int) -> uuid.UUID:
    return uuid.UUID(int=0x0190_0000_0000_7000_8000_0000_0000_1000 + n)


def line(no: int, unit: int, qty: int = 1, rate: int | None = 500, **kw: Any) -> LineInput:
    values: dict[str, Any] = {
        "line_no": no,
        "variant_id": vid(no),
        "product_id": vid(100 + no),
        "category_ids": frozenset({vid(200 + no)}),
        "name": f"Item {no}",
        "label": "Regular",
        "qty": qty,
        "unit_price_paise": unit,
        "tax_rate_bps": rate,
        "hsn": "996331" if rate is not None else None,
        **kw,
    }
    return LineInput(**values)


def address(state: str = "29", *, fee: int = 4000, min_order: int = 0, serviceable: bool = True) -> DeliveryContext:
    return DeliveryContext(
        has_address=True,
        serviceable=serviceable,
        zone_fee_paise=fee if serviceable else 0,
        zone_min_order_paise=min_order if serviceable else 0,
        destination_state=state,
    )


NO_ADDRESS = DeliveryContext(has_address=False, serviceable=False)


def snap(*lines: LineInput, **kw: Any) -> PricingSnapshot:
    values: dict[str, Any] = {
        "outlet_id": OUTLET,
        "outlet_state": "29",
        "outlet_gstin": "29ABCDE1234F1Z5",
        "outlet_open": True,
        "now": NOW,
        "lines": tuple(lines),
        "tax_mode": TaxMode.INCLUSIVE,
        "place_rule": PlaceOfSupplyRule.DESTINATION,
        "packaging_fee_paise": 1000,
        "packaging": FeeConfig(500, SAC),
        "delivery_fee": FeeConfig(500, SAC),
        "delivery": address(),
        "free_delivery_threshold_paise": 49900,
        "min_order_base": ThresholdBase.PRE_DISCOUNT,
        "free_delivery_base": ThresholdBase.POST_DISCOUNT,
        "rounding": "half_up",
        "coupon": None,
    }
    values.update(kw)
    return PricingSnapshot(**values)


def rule(code: str = "SAVE10", **kw: Any) -> CouponRule:
    values: dict[str, Any] = {
        "id": uuid.UUID("01900000-0000-7000-8000-00000000c001"),
        "code": code,
        "type": "PERCENT",
        "status": "ACTIVE",
        "valid_from": NOW - timedelta(days=1),
        "valid_to": NOW + timedelta(days=30),
        "created_at": NOW - timedelta(days=2),
        "percent_bps": 1000,
        **kw,
    }
    return CouponRule(**values)


def coupon(r: CouponRule | None = None, **customer: Any) -> CouponInput:
    ctx = CustomerContext(uuid.UUID("01900000-0000-7000-8000-00000000d001"), **customer)
    return CouponInput(r or rule(), ctx)


def replace(s: PricingSnapshot, **kw: Any) -> PricingSnapshot:
    return dataclasses.replace(s, **kw)
