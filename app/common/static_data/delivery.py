"""
PURPOSE:    Delivery enums, the delivery state table and limits (Phase 9a, ADR 0040): riders, shifts, offers, the
            delivery lifecycle (one State class per status in modules.delivery.states).
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.delivery (models CHECKs, states, strategies, dispatch, services, routers), migration 0043, tests

RULES:
  - an order has at most ONE active delivery (UNASSIGNED / OFFERED / ACCEPTED / PICKED_UP): uq_deliveries_order_active;
  - a delivery has at most ONE pending offer, a rider at most one pending offer at a time (partial UNIQUEs);
  - a rider holds at most `max_active` ACCEPTED / PICKED_UP deliveries (CHECK on riders.active_count, row lock).
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType


class DeliveryStatus(StrEnum):
    UNASSIGNED = "UNASSIGNED"  # waiting for a rider (the dispatch queue)
    OFFERED = "OFFERED"  # one rider has a pending offer
    ACCEPTED = "ACCEPTED"  # a rider took it, on the way to the outlet
    PICKED_UP = "PICKED_UP"  # the food left the outlet (order OUT_FOR_DELIVERY)
    DELIVERED = "DELIVERED"  # handed over, proven by the customer's OTP
    FAILED = "FAILED"  # could not be delivered (order FAILED_DELIVERY; a reattempt is a NEW delivery)
    CANCELLED = "CANCELLED"  # the order was cancelled before pickup


D = DeliveryStatus
DELIVERY_TRANSITIONS: MappingProxyType[DeliveryStatus, frozenset[DeliveryStatus]] = MappingProxyType(
    {
        D.UNASSIGNED: frozenset({D.OFFERED, D.ACCEPTED, D.CANCELLED}),  # ACCEPTED: a dispatcher's assign
        D.OFFERED: frozenset({D.UNASSIGNED, D.ACCEPTED, D.CANCELLED}),  # UNASSIGNED: rejected / expired / withdrawn
        D.ACCEPTED: frozenset(
            {D.UNASSIGNED, D.PICKED_UP, D.CANCELLED}
        ),  # UNASSIGNED: revoked (a reassign swaps the rider)
        D.PICKED_UP: frozenset({D.DELIVERED, D.FAILED}),
        D.DELIVERED: frozenset(),
        D.FAILED: frozenset(),
        D.CANCELLED: frozenset(),
    }
)
ACTIVE_DELIVERY: frozenset[DeliveryStatus] = frozenset({D.UNASSIGNED, D.OFFERED, D.ACCEPTED, D.PICKED_UP})
RIDER_HOLDING: frozenset[DeliveryStatus] = frozenset({D.ACCEPTED, D.PICKED_UP})  # counts against max_active
CANCELLABLE_DELIVERY: frozenset[DeliveryStatus] = frozenset({D.UNASSIGNED, D.OFFERED, D.ACCEPTED})


class OfferOutcome(StrEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    WITHDRAWN = "WITHDRAWN"  # the delivery was cancelled / assigned by a dispatcher meanwhile


class Vehicle(StrEnum):
    BICYCLE = "BICYCLE"
    SCOOTER = "SCOOTER"
    MOTORBIKE = "MOTORBIKE"
    CAR = "CAR"


class KycStatus(StrEnum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"  # only a VERIFIED rider can start a shift
    REJECTED = "REJECTED"


class RiderAssign(StrEnum):
    """DELIVERY_ASSIGN_STRATEGY: how the dispatch loop picks a rider (MANUAL: it does not; dispatchers assign)."""

    NEAREST = "NEAREST"
    LEAST_LOAD = "LEAST_LOAD"
    MANUAL = "MANUAL"


class FailReason(StrEnum):
    CUSTOMER_UNREACHABLE = "CUSTOMER_UNREACHABLE"
    WRONG_ADDRESS = "WRONG_ADDRESS"
    CUSTOMER_REFUSED = "CUSTOMER_REFUSED"
    UNSAFE_LOCATION = "UNSAFE_LOCATION"
    VEHICLE_BREAKDOWN = "VEHICLE_BREAKDOWN"
    OTHER = "OTHER"


class ConfirmReason(StrEnum):
    """9c-1: why a dispatcher confirmed a handover the customer's code could not prove (stored with the cash)."""

    CODE_LOCKED = "CODE_LOCKED"  # too many wrong codes
    CUSTOMER_CANNOT_SEE_CODE = "CUSTOMER_CANNOT_SEE_CODE"
    OTHER = "OTHER"


# events on foodapp.delivery.events.v1 (aggregate = the ORDER: per-order ordering with the order's own events)
DELIVERY_CREATED = "DeliveryCreated"
DELIVERY_OFFERED = "DeliveryOffered"
DELIVERY_ASSIGNED = "DeliveryAssigned"  # a rider accepted, or a dispatcher assigned
DELIVERY_UNASSIGNED = "DeliveryUnassigned"  # revoked by a dispatcher
DELIVERY_PICKED_UP = "DeliveryPickedUp"
DELIVERY_DELIVERED = "DeliveryDelivered"
DELIVERY_FAILED = "DeliveryFailed"
DELIVERY_CANCELLED = "DeliveryCancelled"

OTP_DIGITS = 4

# 9b-2 ETA (delivery.eta): a city's typical moving speed per vehicle (km/h), used when the device's own speed is
# missing or not believable (outside ETA_SPEED_BELIEVABLE_KMH). Rough on purpose: the ETA is an estimate.
VEHICLE_SPEED_KMH: dict[str, float] = {
    Vehicle.BICYCLE: 12.0,
    Vehicle.SCOOTER: 22.0,
    Vehicle.MOTORBIKE: 25.0,
    Vehicle.CAR: 20.0,
}
ETA_SPEED_BELIEVABLE_KMH: tuple[float, float] = (5.0, 60.0)
