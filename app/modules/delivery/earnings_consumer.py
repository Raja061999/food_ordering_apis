"""
PURPOSE:    The `rider-earnings` consumer of foodapp.delivery.events.v1 (9c-2a, ADR 0044): a DeliveryDelivered or
            DeliveryFailed -> the delivery's EARNING in the rider's earnings ledger, exactly once (dedupe marker +
            EARNING + balance in ONE transaction), or a row in rider_earnings_pending when its outlet has no rate card
            in force at the delivery's finished_at (priced later: earnings.price_pending).
LAYER:      modules / delivery (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), delivery.earnings.record_earning
USED BY:    workers.delivery_worker

WHY A CONSUMER (not the deliver transaction): pricing a delivery is not part of handing food over. Keeping it out
of `deliver` keeps that hot path at its pinned statement count (the pay FACTS are measured inside the finishing
UPDATE, at no extra statement), and a pricing bug / missing rate card can never block a handover. The money is still
exact: the event is written in the deliver transaction (outbox), so every finished delivery is priced or parked once
the worker catches up; verify_rider_earnings reports any finished delivery with neither, older than
RIDER_EARNINGS_LAG_MINUTES.
ORDERING: COMMUTATIVE + a DB-state gate. The write reads the delivery's CURRENT row (DELIVERED / FAILED rows and
their pay facts never change again) and the card in force at its finished_at (not "now"), and is idempotent per
delivery (existence check under the rider lock; UNIQUE (delivery_id, kind) as the backstop even without the dedupe
marker), so order, duplicates and redelivery after a crash do not matter. Every other event on the topic (offers,
pickups, the rider cash / pay events themselves) is acknowledged with no transaction and no dedupe row.
FIRST DEPLOY: the group starts at the earliest retained offset; deliveries finished before 0046 have no stored
straight_m and are acknowledged unpaid (metric outcome="legacy").
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from app.common.static_data.delivery import DELIVERY_DELIVERED, DELIVERY_FAILED
from app.common.static_data.kafka_topics import Topic
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord, Outcome
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.retry_policy import NonRetryableError
from app.modules.delivery.earnings import record_earning
from app.modules.delivery.events import AGGREGATE

_TRIGGERS = frozenset({DELIVERY_DELIVERED, DELIVERY_FAILED})


class RiderEarningsConsumer(IdempotentDbConsumer):
    """DeliveryDelivered / DeliveryFailed -> the delivery's EARNING (exactly-once effect)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.DELIVERY_EVENTS.value,)
    group_id: ClassVar[str] = "rider-earnings"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        if envelope.aggregate_type != AGGREGATE or envelope.event_type not in _TRIGGERS:
            return Outcome.PROCESSED  # not ours: no transaction, no dedupe row
        return await super().consume(envelope, record)

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            return uuid.UUID(envelope.payload["delivery_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad {envelope.event_type}: {type(exc).__name__}") from exc  # poison -> DLQ

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        await record_earning(uow, prepared)  # a rider lock timeout is retried through the tiers
