"""
PURPOSE:    The `rider-payouts` consumer of foodapp.delivery.events.v1 (Phase 9c-2b-2, ADR 0046): a RiderPayoutApproved
            -> the batch's approved lines sent to the bank (payout_sender.send_batch: claim, call, settle).
LAYER:      modules / delivery (consumer)
DEPENDS ON: messaging.base_consumer (BaseKafkaConsumer), delivery.payout_sender, delivery.bank
USED BY:    workers.delivery_worker

WHY NO DEDUPE MARKER: the effect is idempotent by the database state, not by the event. A line is sent only after a
claim (APPROVED -> SENDING, SKIP LOCKED) and the bank's transfer key is the line's id, so a redelivered event, two
partitions' worth of replicas or the delivery.payouts_send job racing this consumer can never pay a line twice: a
second run finds nothing APPROVED. A dedupe row would add a transaction and protect nothing.
ORDERING: COMMUTATIVE (only RiderPayoutApproved is acted on; every other event on the topic is acknowledged).
FAILURES: the consumer never raises for the bank (an outage leaves the lines for the job: retry tiers would only
retry the same outage); a bad payload is poison (DLQ). A DB error goes through the retry tiers as usual.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.kafka_topics import Topic
from app.common.static_data.rider_pay import RIDER_PAYOUT_APPROVED
from app.core.config import Settings
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Publisher
from app.messaging.envelope import EventEnvelope
from app.messaging.retry_policy import NonRetryableError, RetryPolicy
from app.modules.delivery.bank import PayoutBank, build_bank
from app.modules.delivery.events import PAYOUT_BATCH_AGGREGATE
from app.modules.delivery.payout_sender import send_batch


class RiderPayoutSenderConsumer(BaseKafkaConsumer):
    """RiderPayoutApproved -> the batch's lines sent to the bank (idempotent by the lines' state)."""

    topics: ClassVar[tuple[str, ...]] = (Topic.DELIVERY_EVENTS.value,)
    group_id: ClassVar[str] = "rider-payouts"
    ordering: ClassVar[ConsumerOrdering] = ConsumerOrdering.COMMUTATIVE

    def __init__(
        self,
        settings: Settings,
        publisher: Publisher,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        bank: PayoutBank | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        super().__init__(settings, publisher, retry_policy=retry_policy)
        self.session_factory = session_factory
        self.bank: Any = bank or build_bank(settings)  # lives as long as the worker: one breaker per process

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        if envelope.aggregate_type != PAYOUT_BATCH_AGGREGATE or envelope.event_type != RIDER_PAYOUT_APPROVED:
            return  # not ours: acknowledged, nothing written
        try:
            batch_id = uuid.UUID(envelope.payload["batch_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise NonRetryableError(f"bad {envelope.event_type}: {type(exc).__name__}") from exc  # poison -> DLQ
        await send_batch(self.session_factory, self.settings, self.bank, batch_id)
