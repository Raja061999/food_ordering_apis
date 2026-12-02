"""
PURPOSE:    The `invoicing` consumer of foodapp.orders.events.v1 (7c-2, D5): an online order that became DELIVERED
            gets its GST invoice, exactly once (dedupe marker + the invoice in ONE transaction; uq_invoices_order
            behind it).
LAYER:      modules / invoices (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), invoices.service, orders.events
USED BY:    workers.billing_worker

ORDERING: COMMUTATIVE, not LAST_WRITE_WINS: the step is decided by the order's CURRENT row under its lock
          (issue_if_delivered), not by the event: a duplicate finds the invoice already there; a counter sale (invoiced
          when paid) or an order that is not delivered issues nothing. Only OrderStatusChanged -> DELIVERED is opened;
          every other order event is acknowledged without a transaction or a dedupe row.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.order_status import OrderStatus
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import ConsumerOrdering, InboundRecord, Outcome
from app.messaging.envelope import EventEnvelope
from app.messaging.idempotent import IdempotentDbConsumer
from app.messaging.retry_policy import NonRetryableError
from app.modules.invoices.service import issue_if_delivered
from app.modules.orders.events import ORDER_STATUS_CHANGED


class InvoicingConsumer(IdempotentDbConsumer):
    """OrderStatusChanged(DELIVERED) -> the order's invoice (exactly-once effect on at-least-once delivery)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.ORDERS_EVENTS.value,)
    group_id: ClassVar[str] = "invoicing"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        if envelope.event_type != ORDER_STATUS_CHANGED or envelope.payload.get("status") != OrderStatus.DELIVERED:
            return Outcome.PROCESSED  # not ours: no transaction, no dedupe row
        return await super().consume(envelope, record)

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            return uuid.UUID(envelope.payload["order_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad OrderStatusChanged: {type(exc).__name__}") from exc  # poison -> DLQ

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        await issue_if_delivered(uow.session, prepared)  # a lock timeout is retried through the tiers
