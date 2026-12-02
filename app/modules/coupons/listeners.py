"""
PURPOSE:    Subscribes coupon observers to the process EventBus (called once from the lifespan).
LAYER:      modules / coupons (wiring)
DEPENDS ON: core.container, modules.coupons.cache
USED BY:    app.main.lifespan
"""

from __future__ import annotations

from app.core.container import AppContainer
from app.modules.coupons.cache import CouponListInvalidator
from app.modules.coupons.events import CouponsChanged


def register_listeners(container: AppContainer) -> None:
    """CouponsChanged -> bump the coupon list cache version."""
    container.events.subscribe(CouponsChanged, CouponListInvalidator(container.redis, container.settings))
