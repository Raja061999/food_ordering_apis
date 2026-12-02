"""
PURPOSE:    Coupon domain events on the in-process EventBus (Observer), published AFTER COMMIT of an admin write.
LAYER:      modules / coupons
USED BY:    modules.coupons.admin_service (publish), modules.coupons.cache (CouponListInvalidator subscribes)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CouponsChanged:
    """A coupon definition, its scopes or its allowlist changed: cached coupon lists are stale."""

    coupon_id: uuid.UUID
    reason: str
