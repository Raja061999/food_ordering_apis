"""
PURPOSE:    pricing_hash: sha256 of the canonical JSON (sorted keys; ints and strings only; hash_schema_version) of
            every amount-deciding input. Two equal hashes = the same price.
            Time- and usage-dependent inputs enter through their EFFECT, not their raw value: `now` through
            outlet_open and the coupon outcome, coupon usage counts through the coupon outcome. Otherwise the hash
            would change every second and every time someone else redeems the coupon.
LAYER:      pricing (domain, pure)
DEPENDS ON: stdlib, static_data.pricing
USED BY:    PriceDirector, 5b checkout (stale-price check)

RULE: the hash is a STALENESS check, not authentication. A client cannot forge a price with it: 5b ALWAYS
      recomputes the price from the database and only compares hashes to tell the customer "the price changed".
RULE: changing what is hashed or how = bump HASH_SCHEMA_VERSION (the golden-value test fails until you do).
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from app.common.static_data.pricing import HASH_SCHEMA_VERSION, PlaceOfSupplyRule

if TYPE_CHECKING:
    from app.pricing.breakdown import CouponResult
    from app.pricing.snapshot import PricingSnapshot


def canonical_inputs(snapshot: PricingSnapshot, coupon: CouponResult | None) -> dict[str, Any]:
    s = snapshot
    rule = s.coupon.rule if s.coupon else None
    return {
        "hash_schema_version": HASH_SCHEMA_VERSION,
        "outlet_id": str(s.outlet_id),
        "outlet_state": s.outlet_state or "",
        "outlet_open": int(s.outlet_open),
        "tax_mode": str(s.tax_mode),
        "place_rule": str(s.place_rule),
        "rounding": s.rounding,
        "lines": [
            {
                "line_no": li.line_no,
                "variant_id": str(li.variant_id),
                "qty": li.qty,
                "unit_price_paise": li.unit_price_paise,
                "tax_rate_bps": -1 if li.tax_rate_bps is None else li.tax_rate_bps,
                "hsn": li.hsn or "",
                "available": int(li.available),
                "categories": sorted(str(c) for c in li.category_ids),
            }
            for li in s.lines
        ],
        "packaging": [s.packaging_fee_paise, _rate(s.packaging.rate_bps), s.packaging.sac or ""],
        "delivery_fee": [_rate(s.delivery_fee.rate_bps), s.delivery_fee.sac or ""],
        "delivery": [
            int(s.delivery.has_address),
            int(s.delivery.serviceable),
            s.delivery.zone_fee_paise,
            s.delivery.zone_min_order_paise,
            # the destination state decides the tax heads only under DESTINATION (OUTLET: always the outlet's state)
            (s.delivery.destination_state or "") if s.place_rule is PlaceOfSupplyRule.DESTINATION else "",
        ],
        "thresholds": [s.free_delivery_threshold_paise, str(s.min_order_base), str(s.free_delivery_base)],
        "coupon": None
        if rule is None or coupon is None
        else {
            "id": str(rule.id),
            "code": rule.code,
            "type": rule.type,
            "terms": [
                _rate(rule.percent_bps),
                _rate(rule.flat_paise),
                _rate(rule.max_discount_paise),
                rule.min_order_paise,
                int(rule.stackable),
                rule.priority,
                sorted([kind, str(ref)] for kind, ref in rule.scopes),
            ],
            "applicable": int(coupon.applicable),
            "reason": coupon.reason or "",
        },
    }


def pricing_hash(snapshot: PricingSnapshot, coupon: CouponResult | None) -> str:
    body = json.dumps(canonical_inputs(snapshot, coupon), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _rate(value: int | None) -> int:
    return -1 if value is None else value
