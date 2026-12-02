"""
PURPOSE:    Delivery events on foodapp.delivery.events.v1 (9a): created / offered / assigned / unassigned / picked up /
            delivered / failed / cancelled, written to the outbox in the SAME transaction as the change.
LAYER:      modules / delivery (domain events)
DEPENDS ON: messaging.outbox, static_data (kafka_topics, delivery)
USED BY:    delivery (dispatch, service, commands, cash, earnings, settlement, payouts); consumers: 9b tracking /
            live relay, 9c-2a rider-earnings (DeliveryDelivered / DeliveryFailed), 9c-2b-2 the payout sender
            (RiderPayoutApproved), 10 notifications

Aggregate = the delivery (aggregate_version = its version: consumers order a delivery's events by it). The payload
carries the order and outlet ids, never the rider's position or any customer PII.
"""

from __future__ import annotations

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.rider_cash import RIDER_CASH_HELD_TOO_LONG
from app.messaging.outbox import OutboxMessage
from app.modules.delivery.models import Delivery, Rider, RiderPayoutBatch

AGGREGATE = "delivery"


def delivery_event(delivery: Delivery, event_type: str, **extra: object) -> OutboxMessage:
    return OutboxMessage(
        topic=Topic.DELIVERY_EVENTS.value,
        event_type=event_type,
        aggregate_type=AGGREGATE,
        aggregate_id=str(delivery.id),
        aggregate_version=delivery.version,
        payload={
            "delivery_id": str(delivery.id),
            "order_id": str(delivery.order_id),
            "outlet_id": str(delivery.outlet_id),
            "attempt": delivery.attempt,
            "status": delivery.status,
            "rider_id": str(delivery.rider_id) if delivery.rider_id else None,
            "version": delivery.version,
            **extra,
        },
    )


# ---------------------------------------------------------------- 9c-1: COD cash (ADR 0043)
RIDER_AGGREGATE = "rider"
OUTLET_AGGREGATE = "outlet"


def rider_cash_event(rider: Rider, event_type: str, **payload: object) -> OutboxMessage:
    """
    A rider cash event: aggregate = the RIDER (aggregate_version = the rider row's version after the change, so a
    consumer orders one rider's cash events). Ids and amounts only. The live relay routes by aggregate type and ignores
    these (no live stream shows cash).
    """
    return OutboxMessage(
        topic=Topic.DELIVERY_EVENTS.value,
        event_type=event_type,
        aggregate_type=RIDER_AGGREGATE,
        aggregate_id=str(rider.id),
        aggregate_version=rider.version,
        payload={
            "rider_id": str(rider.id),
            "outlet_id": str(rider.home_outlet_id),
            "cash_in_hand_paise": rider.cash_in_hand_paise,
            "shortfall_open_paise": rider.shortfall_open_paise,
            "version": rider.version,
            **payload,
        },
    )


def held_too_long_event(outlet_id: str, rider_ids: list[str], total: int, hours: int) -> OutboxMessage:
    """One capped alert per outlet per aging run: at most HELD_TOO_LONG_EVENT_MAX_RIDERS ids, `total` exact."""
    return OutboxMessage(
        topic=Topic.DELIVERY_EVENTS.value,
        event_type=RIDER_CASH_HELD_TOO_LONG,
        aggregate_type=OUTLET_AGGREGATE,
        aggregate_id=outlet_id,
        payload={"outlet_id": outlet_id, "rider_ids": rider_ids, "total": total, "max_hold_hours": hours},
    )


# ---------------------------------------------------------------- 9c-2a: rider pay (ADR 0044)
def rider_pay_event(rider: Rider, event_type: str, **payload: object) -> OutboxMessage:
    """
    A rider pay event (earning recorded, variance resolved, adjustment approved): aggregate = the RIDER, like the cash
    events (one rider's money events share one version sequence). Ids and amounts only.
    """
    return OutboxMessage(
        topic=Topic.DELIVERY_EVENTS.value,
        event_type=event_type,
        aggregate_type=RIDER_AGGREGATE,
        aggregate_id=str(rider.id),
        aggregate_version=rider.version,
        payload={
            "rider_id": str(rider.id),
            "outlet_id": str(rider.home_outlet_id),
            "earnings_balance_paise": rider.earnings_balance_paise,
            "cash_in_hand_paise": rider.cash_in_hand_paise,
            "shortfall_open_paise": rider.shortfall_open_paise,
            "version": rider.version,
            **payload,
        },
    )


# ---------------------------------------------------------------- 9c-2b-1: payouts (ADR 0045)
PAYOUT_BATCH_AGGREGATE = "rider_payout_batch"


def payout_batch_event(batch: RiderPayoutBatch, event_type: str, **payload: object) -> OutboxMessage:
    """
    A payout batch event (drafted / approved / cancelled or expired): aggregate = the BATCH (aggregate_version = its
    row version after the change). Ids and amounts only: no rider names, no account details; a consumer reads the
    lines from the database. The live relay ignores this aggregate.
    """
    return OutboxMessage(
        topic=Topic.DELIVERY_EVENTS.value,
        event_type=event_type,
        aggregate_type=PAYOUT_BATCH_AGGREGATE,
        aggregate_id=str(batch.id),
        aggregate_version=batch.version,
        payload={
            "batch_id": str(batch.id),
            "outlet_id": str(batch.outlet_id),
            "status": batch.status,
            "total_paise": batch.total_paise,
            "line_count": batch.line_count,
            "version": batch.version,
            **payload,
        },
    )
