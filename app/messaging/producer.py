"""
PURPOSE:    Thin wrapper over AIOKafkaProducer with the durability/ordering settings from SPEC 2.8.
LAYER:      messaging (infrastructure)
DEPENDS ON: aiokafka, core.config, messaging.envelope
USED BY:    outbox publisher (Phase 4), BaseKafkaConsumer (retry/DLQ forwarding), scripts/kafka_demo_produce.py

RULE: request handlers NEVER publish directly; they write to the outbox in their DB transaction (Phase 4) and
      the outbox publisher uses this class. That is why the producer is owned by worker processes, not by the API
      lifespan.
"""

from __future__ import annotations

import asyncio
from types import TracebackType
from typing import Self

from aiokafka import AIOKafkaProducer
from aiokafka.structs import RecordMetadata

from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.messaging.envelope import EventEnvelope, KafkaHeaders

log = get_logger(LoggerName.INTEGRATION)


class ProducerNotReadyError(Exception):
    """The producer has not connected to Kafka (yet)."""


class EventProducer:
    """
    PATTERN: Singleton (per worker process, created/closed by the worker's lifecycle) wrapping an Adapter-style
        facade over AIOKafkaProducer.

    WHY: one producer per process batches efficiently and keeps the idempotent-producer sequence numbers
        consistent; per-call producers would defeat both.

    HOW TO EXTEND: add send options (e.g. transactions) here, not at call sites. Call sites only know
        `publish(topic, envelope)`.

    USED BY: outbox publisher (messaging.outbox_publisher), BaseKafkaConsumer retry/DLQ forwarding, demo scripts.
    """

    def __init__(self, settings: Settings, *, client_id: str | None = None) -> None:
        self._producer = AIOKafkaProducer(
            bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS,
            client_id=client_id or settings.KAFKA_CLIENT_ID,
            # SAFETY: acks=all + idempotence = no loss on leader failover and no duplicates from producer retries.
            acks="all",
            enable_idempotence=True,
            # PERF: lz4 is cheap on CPU with good ratio for JSON; small linger lets batches form under load.
            compression_type="lz4",
            linger_ms=5,
            max_batch_size=64 * 1024,
            request_timeout_ms=15_000,
        )
        self._started = False

    async def start(self) -> None:
        """Connect and fetch cluster metadata."""
        await self._producer.start()
        self._started = True
        log.info("kafka.producer_started")

    async def stop(self) -> None:
        """Flush pending batches and close."""
        if self._started:
            await self._producer.stop()
            self._started = False
            log.info("kafka.producer_stopped")

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.stop()

    async def publish(self, topic: str, envelope: EventEnvelope) -> RecordMetadata:
        """
        Publish an envelope keyed by `aggregate_id` and wait for the broker ack.

        ASYNC: `traceparent` is injected into the headers by the OTel aiokafka instrumentation.
        """
        return await self.publish_raw(topic, value=envelope.to_bytes(), key=envelope.key(), headers=envelope.headers())

    async def enqueue(self, topic: str, envelope: EventEnvelope) -> asyncio.Future[RecordMetadata]:
        """
        Hand the record to the producer's batch and return a future that resolves on the broker ack (acks=all).
        PERF: lets the outbox publisher send a whole batch and await all acks together instead of one round trip
        per event; ordering inside a partition is still the send order (idempotent producer).
        """
        if not self._started:
            # SAFETY: aiokafka's send() on a never-started producer waits for metadata FOREVER (measured: no
            # timeout); fail fast instead so callers (outbox publisher) never hang while holding row locks.
            raise ProducerNotReadyError("Kafka producer is not connected")
        future: asyncio.Future[RecordMetadata] = await self._producer.send(
            topic, value=envelope.to_bytes(), key=envelope.key(), headers=envelope.headers()
        )
        return future

    async def publish_raw(
        self, topic: str, *, value: bytes | None, key: bytes | None, headers: KafkaHeaders
    ) -> RecordMetadata:
        """Publish pre-encoded bytes (retry/DLQ forwarding keeps the original value and key byte-for-byte)."""
        metadata: RecordMetadata = await self._producer.send_and_wait(topic, value=value, key=key, headers=headers)
        return metadata
