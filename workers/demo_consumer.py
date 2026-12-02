"""
PURPOSE:    Dev-only demo consumer for `foodapp.demo.ping.v1`, proving the BaseKafkaConsumer template end to end:
            consume, dedupe, handle (touches Postgres + Redis so the trace shows DB/cache spans), retry routing
            and DLQ.
LAYER:      workers
DEPENDS ON: messaging.base_consumer, core.container
USED BY:    `uv run python -m workers.demo_consumer` with `scripts/kafka_demo_produce.py`

Payload `{"mode": "ok" | "transient" | "permanent"}` chooses the outcome.
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from app.common.static_data.kafka_topics import Topic
from app.core.config import Settings
from app.core.container import AppContainer
from app.messaging.base_consumer import BaseKafkaConsumer, ConsumerOrdering, InboundRecord, Publisher
from app.messaging.envelope import EventEnvelope
from app.messaging.retry_policy import NonRetryableError, RetryableError
from workers.runner import run_consumer


class DemoPingConsumer(BaseKafkaConsumer):
    """Demo consumer. Idempotency is in-memory here; Phase 4 replaces it with `processed_events` in Postgres."""

    topics = (Topic.DEMO_PING.value,)
    group_id = "foodapp.demo.ping"
    ordering = ConsumerOrdering.COMMUTATIVE  # a counter increment: order-free

    def __init__(self, settings: Settings, container: AppContainer, publisher: Publisher) -> None:
        super().__init__(settings, publisher)
        self.container = container
        self._seen: set[str] = set()

    async def is_duplicate(self, envelope: EventEnvelope) -> bool:
        return str(envelope.event_id) in self._seen

    async def mark_processed(self, envelope: EventEnvelope) -> None:
        self._seen.add(str(envelope.event_id))

    async def handle(self, envelope: EventEnvelope, record: InboundRecord) -> None:
        mode = envelope.payload.get("mode", "ok")
        if mode == "transient":
            raise RetryableError("simulated transient failure (dependency timeout)")
        if mode == "permanent":
            raise NonRetryableError("simulated business rule violation")
        # Real I/O so the trace has DB + Redis child spans under the consumer span.
        async with self.container.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await self.container.redis.incr(f"app:{self.settings.ENV.value}:demo:pings")


if __name__ == "__main__":
    asyncio.run(run_consumer(DemoPingConsumer, service_name="food-worker-demo"))
