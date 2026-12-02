"""
PURPOSE:    The `kitchen-kot` consumer of foodapp.orders.events.v1 (7a decision D2): an OrderConfirmed -> the order's
            KOTs (kitchen.tickets.create_for_order), exactly once (dedupe marker + tickets in ONE transaction).
LAYER:      modules / kitchen (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), kitchen.tickets, orders.events
USED BY:    workers.kitchen_worker

ORDERING: COMMUTATIVE, not LAST_WRITE_WINS: creation is idempotent per (order, station) (uq_kots_order_station) and
          decided by the order's CURRENT row under its lock, not by the event: an OrderConfirmed that arrives after
          the order was cancelled creates nothing; a duplicate finds its tickets already there. Other order events
          are not this consumer's business: they are acknowledged without a transaction or a dedupe row.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from app.common.static_data.kafka_topics import Topic
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord, Outcome
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.retry_policy import NonRetryableError
from app.modules.kitchen.tickets import create_for_order
from app.modules.orders.events import ORDER_CONFIRMED


class KotGenerationConsumer(IdempotentDbConsumer):
    """OrderConfirmed -> KOTs (exactly-once effect on at-least-once delivery)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.ORDERS_EVENTS.value,)
    group_id: ClassVar[str] = "kitchen-kot"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        if envelope.event_type != ORDER_CONFIRMED:
            return Outcome.PROCESSED  # not ours: no transaction, no dedupe row
        return await super().consume(envelope, record)

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            return uuid.UUID(envelope.payload["order_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad OrderConfirmed: {type(exc).__name__}") from exc  # poison -> DLQ

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        await create_for_order(uow, self.settings, prepared)  # an OrderBusyError is retried through the tiers
