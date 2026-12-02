"""
PURPOSE:    THE coupon-reason masking function shared by every customer-facing path (validate endpoint, cart apply,
            priced cart): unknown, inactive, not-allowlisted, wrong-outlet and not-yet-valid codes collapse to
            COUPON_INVALID with no detail; every other reason is shown with its detail (e.g. MIN_ORDER shortfall).
LAYER:      modules / coupons (pure: no I/O; importable by the pricing package)
DEPENDS ON: static_data.coupons, coupons.engine (RejectedCoupon)
USED BY:    coupons.validation, cart.service, pricing (coupon step)
"""

from __future__ import annotations

from typing import Any

from app.common.static_data.coupons import (
    PUBLIC_INVALID_CODE,
    PUBLIC_INVALID_MESSAGE,
    REASON_MESSAGES,
    UNIFORM_REASONS,
    CouponReason,
)
from app.modules.coupons.engine import RejectedCoupon


def public_reason(reason: CouponReason) -> str:
    """The reason a customer may see (uniform reasons collapse to COUPON_INVALID)."""
    return PUBLIC_INVALID_CODE if reason in UNIFORM_REASONS else str(reason)


def public_rejection(rejected: RejectedCoupon) -> dict[str, Any]:
    """Customer view of a rejection: uniform reasons carry no detail at all."""
    if rejected.reason in UNIFORM_REASONS:
        return {"code": rejected.code, "reason": PUBLIC_INVALID_CODE, "message": PUBLIC_INVALID_MESSAGE, "detail": {}}
    return {
        "code": rejected.code,
        "reason": str(rejected.reason),
        "message": REASON_MESSAGES[rejected.reason].format(**rejected.detail),
        "detail": dict(rejected.detail),
    }
