"""
PURPOSE:    The `delivery-dispatch` consumer of foodapp.orders.events.v1 (9a, ADR 0040): an OrderStatusChanged to
            PREPARING (or READY, if it arrives late) -> the order's delivery in the dispatch queue, exactly once
            (dedupe marker + delivery in ONE transaction).
LAYER:      modules / delivery (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), delivery.dispatch.create_for_order, orders.events
USED BY:    workers.delivery_worker

ORDERING: COMMUTATIVE: creation is decided by the order's CURRENT row under its lock (dispatch.create_for_order), not
by the event, and is idempotent (one delivery per order unless a dispatcher reattempts): a late PREPARING after
READY, a duplicate, or an event for an order cancelled meanwhile create nothing extra. Other order events are
acknowledged without a transaction or a dedupe row.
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
from app.modules.delivery.dispatch import DISPATCHABLE, create_for_order
from app.modules.orders.events import ORDER_STATUS_CHANGED

_TRIGGERS = frozenset(s.value for s in DISPATCHABLE)


class DeliveryCreationConsumer(IdempotentDbConsumer):
    """OrderStatusChanged (PREPARING / READY) -> the order's delivery (exactly-once effect)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.ORDERS_EVENTS.value,)
    group_id: ClassVar[str] = "delivery-dispatch"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        if envelope.event_type != ORDER_STATUS_CHANGED or envelope.payload.get("status") not in _TRIGGERS:
            return Outcome.PROCESSED  # not ours: no transaction, no dedupe row
        return await super().consume(envelope, record)

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            return uuid.UUID(envelope.payload["order_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad OrderStatusChanged: {type(exc).__name__}") from exc  # poison -> DLQ

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        await create_for_order(uow, self.settings, prepared)  # an OrderBusyError is retried through the tiers
