"""
PURPOSE:    The delivery ETA (9b-2, ADR 0042): seconds until the food reaches the customer, from the rider's latest
            position. Before pickup the rider rides to the outlet first, then to the drop-off.
LAYER:      modules / delivery (domain, PURE: no I/O, unit-tested)
DEPENDS ON: static_data.delivery (vehicle speeds)
USED BY:    delivery.live (the location fan-out and the customer's delivery stream)

ACCURACY: an ESTIMATE, labelled so in the API: straight-line distance x a road factor, at a believable speed. No
          traffic, no road graph, no time spent waiting at the outlet. A routing service would be a new strategy.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass

from app.common.static_data.delivery import ETA_SPEED_BELIEVABLE_KMH, VEHICLE_SPEED_KMH, Vehicle

EARTH_RADIUS_M = 6_371_000.0
Point = tuple[float, float]  # (lat, lng)


def haversine_m(a: Point, b: Point) -> float:
    """Great-circle distance in metres."""
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


@dataclass(frozen=True)
class EtaInput:
    """The legs still to ride, in order (rider -> [outlet ->] drop-off), and what the rider rides / reports."""

    legs: Sequence[Point]
    vehicle: str
    speed_kmh: float | None = None


class EtaStrategy(ABC):
    """
    PATTERN:      Strategy.
    WHY:          How long a ride takes is a policy that will change (a routing service, learned per-outlet speeds);
                  the live streams only need "seconds from here". Swapping the estimator touches nothing else.
    HOW TO EXTEND: subclass, implement seconds(); choose it in delivery.live.eta_strategy() (e.g. by a setting).
    USED BY:      delivery.live (LocationFanout, DeliveryTrackFeed)
    """

    @abstractmethod
    def seconds(self, ride: EtaInput) -> int:
        """Seconds to ride the legs (>= 0)."""


class StraightLineEta(EtaStrategy):
    """Straight line x road factor, at the device's speed if believable, else the vehicle's typical speed."""

    def __init__(self, road_factor: float) -> None:
        self.road_factor = road_factor

    def speed_kmh(self, ride: EtaInput) -> float:
        low, high = ETA_SPEED_BELIEVABLE_KMH
        if ride.speed_kmh is not None and low <= ride.speed_kmh <= high:
            return ride.speed_kmh
        return VEHICLE_SPEED_KMH.get(ride.vehicle, VEHICLE_SPEED_KMH[Vehicle.MOTORBIKE])

    def seconds(self, ride: EtaInput) -> int:
        metres = sum(haversine_m(a, b) for a, b in zip(ride.legs, ride.legs[1:], strict=False))
        return round(metres * self.road_factor / (self.speed_kmh(ride) / 3.6))
