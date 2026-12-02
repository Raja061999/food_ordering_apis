"""
PURPOSE:    The `inventory-deduct` consumer of foodapp.orders.events.v1 (Phase 8a, D2): when an order's cooking starts
            (OrderStatusChanged -> PREPARING; READY / OUT_FOR_DELIVERY / DELIVERED too, should one be seen first), its
            stock hold is CONSUMED: each ingredient taken from the batches by the item's rule (FEFO / FIFO), exactly
            once (dedupe marker + the deductions in ONE transaction).
LAYER:      modules / inventory (consumer)
DEPENDS ON: messaging.idempotent (IdempotentDbConsumer), inventory.stock, orders.events
USED BY:    workers.inventory_worker

ORDERING: COMMUTATIVE with a DB-state gate: the hold's status under its row lock decides (HELD -> consume; RELEASED /
          CONSUMED / no hold -> nothing). A duplicate, a later status of the same order, or a cancel that got there
          first (which itself consumes once cooking had started) are all no-ops. Other order events are acknowledged
          without a transaction or a dedupe row.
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
from app.modules.inventory.stock import COOKING, InventoryStockPort
from app.modules.orders.events import ORDER_STATUS_CHANGED
from app.modules.orders.models import Order


class InventoryDeductionConsumer(IdempotentDbConsumer):
    """Cooking started -> the order's hold becomes batch deductions (exactly-once effect)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.ORDERS_EVENTS.value,)
    group_id: ClassVar[str] = "inventory-deduct"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    async def consume(self, envelope: EventEnvelope, record: InboundRecord) -> Outcome:
        if envelope.event_type != ORDER_STATUS_CHANGED or envelope.payload.get("status") not in COOKING:
            return Outcome.PROCESSED  # not ours: no transaction, no dedupe row
        return await super().consume(envelope, record)

    async def prepare(self, envelope: EventEnvelope, record: InboundRecord) -> Any:
        try:
            return uuid.UUID(envelope.payload["order_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad OrderStatusChanged: {type(exc).__name__}") from exc  # poison -> DLQ

    async def apply(self, uow: UnitOfWork, envelope: EventEnvelope, prepared: Any) -> None:
        order = await uow.session.get(Order, prepared)
        if order is not None:
            await InventoryStockPort().consume(uow.session, order)  # a lock timeout is retried through the tiers
