"""
PURPOSE:    The pay facts of a finished delivery (9c-2a, ADR 0044), measured ONCE, inside the UPDATE that finishes it
            (handover._finish -> DeliveryStateMachine.transition also_set), so they never change afterwards and cost no
            extra statement on the deliver / fail hot path:
              - straight_m (DELIVERED and FAILED): outlet -> drop-off, geodesic metres (PostGIS ST_Distance on
                geography = the WGS84 spheroid), rounded to a whole metre. The pay's "road km" is this times the rate
                card's road factor; the rider's GPS path is never used (noisy, private, gameable);
              - attempt_m / attempt_proven (FAILED only): the rider's LATEST fix (rider_positions), if the server
                received it within DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS, -> the drop-off in metres; proven = the fail
                reason is an attempt at the door (ATTEMPT_REASONS) AND that fix was within DELIVERY_ATTEMPT_RADIUS_M.
LAYER:      modules / delivery (domain: SQL expressions)
DEPENDS ON: delivery.models, orders.models, outlets.models, static_data.rider_pay
USED BY:    delivery.handover (_finish)

PII: the rider's position is read inside the database only; what is stored is a distance in metres, never a point.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import Integer, false, func, select

from app.common.static_data.delivery import DeliveryStatus
from app.common.static_data.rider_pay import ATTEMPT_REASONS
from app.core.config import Settings
from app.modules.delivery.models import Delivery, RiderPosition
from app.modules.orders.models import Order
from app.modules.outlets.models import Outlet


def _metres(a: Any, b: Any) -> Any:
    return func.round(func.ST_Distance(a, b)).cast(Integer)


def finish_facts(settings: Settings, target: DeliveryStatus, fail_reason: str | None = None) -> dict[str, Any]:
    """The also_set values of the finishing UPDATE (correlated to the delivery being updated)."""
    straight = (
        select(_metres(Outlet.location, Order.delivery_location))
        .where(Order.id == Delivery.order_id, Outlet.id == Delivery.outlet_id)
        .correlate(Delivery)
        .scalar_subquery()
    )
    facts: dict[str, Any] = {"straight_m": straight}
    if target is DeliveryStatus.FAILED:
        fresh = func.now() - timedelta(seconds=settings.DELIVERY_ATTEMPT_FIX_MAX_AGE_SECONDS)
        attempt = (
            select(_metres(RiderPosition.location, Order.delivery_location))
            .where(
                RiderPosition.rider_id == Delivery.rider_id,
                Order.id == Delivery.order_id,
                RiderPosition.updated_at >= fresh,  # the SERVER's receive time: a device clock cannot fake freshness
            )
            .correlate(Delivery)
            .scalar_subquery()
        )
        facts["attempt_m"] = attempt
        facts["attempt_proven"] = (
            func.coalesce(attempt <= settings.DELIVERY_ATTEMPT_RADIUS_M, false())
            if fail_reason in ATTEMPT_REASONS
            else false()
        )
    return facts
