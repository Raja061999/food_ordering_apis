"""
PURPOSE:    Outbox publisher: claims unpublished `outbox_events` in batches, publishes them to Kafka (acks=all,
            idempotent producer), and marks each row published ONLY after the broker acknowledged it.
LAYER:      messaging
DEPENDS ON: messaging.outbox (model), messaging.producer, messaging.envelope, core.metrics, OpenTelemetry
USED BY:    workers/outbox_publisher.py, tests/integration/test_outbox.py

GUARANTEES
  at-least-once: a crash between the ack and the UPDATE re-publishes the batch (consumers dedupe on event_id).
  per-aggregate order: a batch only takes the OLDEST unpublished event of each aggregate (the "head"), locked with
    FOR UPDATE SKIP LOCKED. A second publisher skips that locked head and cannot take the aggregate's next event
    either (it is not the head), so two publishers never reorder one aggregate. Order = `seq` (DB sequence).
  Kafka down: publishes fail, rows stay unpublished (publish_attempts / last_error recorded), the loop backs off
    exponentially (max 30 s) and keeps the backlog metrics fresh; nothing is lost and the API is unaffected.
TRACING: the request's `traceparent` stored in the row becomes the parent of the publish span, so one trace spans
    API -> outbox -> Kafka -> consumer.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from aiokafka.structs import RecordMetadata
from opentelemetry import propagate, trace
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import OUTBOX_BACKLOG, OUTBOX_OLDEST_AGE, OUTBOX_PUBLISH_FAILURES, OUTBOX_PUBLISHED
from app.messaging.envelope import EventEnvelope
from app.messaging.outbox import OutboxEvent

log = get_logger("app.outbox")
tracer = trace.get_tracer("app.outbox")
MAX_BACKOFF_S = 30.0


class Enqueuer(Protocol):
    """What the publisher needs from a producer (EventProducer, or a fake in tests)."""

    async def enqueue(self, topic: str, envelope: EventEnvelope) -> asyncio.Future[RecordMetadata]: ...


@dataclass(slots=True)
class BatchResult:
    """One publish round."""

    claimed: int = 0
    published: int = 0
    failed: int = 0


def to_envelope(row: OutboxEvent, producer: str) -> EventEnvelope:
    """The SPEC 2.8 envelope for an outbox row (event_id = row id: stable across re-publishes)."""
    return EventEnvelope(
        event_id=row.id,
        event_type=row.event_type,
        schema_version=row.schema_version,
        aggregate_type=row.aggregate_type,
        aggregate_id=row.aggregate_id,
        occurred_at=row.created_at,
        producer=producer,
        request_id=row.headers.get("request_id"),
        trace_id=row.headers.get("trace_id"),
        aggregate_version=row.aggregate_version,
        payload=row.payload,
    )


class OutboxPublisher:
    """Polling publisher (ADR 0012: polling outbox vs Debezium CDC)."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], producer: Enqueuer, settings: Settings
    ) -> None:
        self.session_factory = session_factory
        self.producer = producer
        self.settings = settings

    @staticmethod
    def _claim(limit: int) -> object:
        """Oldest unpublished event of each aggregate, oldest first, skipping rows another publisher holds."""
        older = aliased(OutboxEvent, name="older")
        head_of_aggregate = (
            select(func.min(older.seq))
            .where(older.aggregate_id == OutboxEvent.aggregate_id, older.published_at.is_(None))
            .scalar_subquery()
        )
        return (
            select(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None), OutboxEvent.seq == head_of_aggregate)
            .order_by(OutboxEvent.seq)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )

    async def publish_batch(self) -> BatchResult:
        """Claim -> send all -> await acks -> mark the acked rows published, in ONE transaction (locks held)."""
        result = BatchResult()
        async with self.session_factory() as session, session.begin():
            rows = list((await session.scalars(self._claim(self.settings.OUTBOX_BATCH_SIZE))).all())  # type: ignore[call-overload]
            result.claimed = len(rows)
            if not rows:
                return result
            sends = [self._send(row) for row in rows]
            outcomes = await asyncio.gather(*sends, return_exceptions=True)
            now = datetime.now(UTC)
            acked: list[OutboxEvent] = []
            for row, outcome in zip(rows, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    row.publish_attempts += 1
                    row.last_error = f"{type(outcome).__name__}: {outcome}"[:200]
                    OUTBOX_PUBLISH_FAILURES.labels(topic=row.topic).inc()
                    result.failed += 1
                else:
                    acked.append(row)
            if acked:
                # SAFETY: only rows whose ack arrived are marked; a crash before COMMIT re-publishes them (dedupe).
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id.in_([r.id for r in acked]))
                    .values(published_at=now)
                    .execution_options(synchronize_session=False)
                )
                for row in acked:
                    OUTBOX_PUBLISHED.labels(topic=row.topic).inc()
            result.published = len(acked)
        if result.failed:
            log.warning("outbox.publish_failed", failed=result.failed, published=result.published)
        return result

    async def _send(self, row: OutboxEvent) -> RecordMetadata:
        parent = propagate.extract(row.headers)  # the API request's trace (if any)
        with tracer.start_as_current_span(
            f"outbox publish {row.topic}",
            context=parent,
            kind=trace.SpanKind.PRODUCER,
            attributes={
                "messaging.destination.name": row.topic,
                "messaging.message.id": str(row.id),
                "outbox.seq": row.seq,
            },
        ):
            # SAFETY: bounded. A broker that stops answering must never keep this transaction (and its row locks)
            # open indefinitely: the row is counted as failed and retried next round.
            async with asyncio.timeout(self.settings.OUTBOX_PUBLISH_TIMEOUT_S):
                future = await self.producer.enqueue(row.topic, to_envelope(row, self.settings.KAFKA_CLIENT_ID))
                return await future

    async def refresh_metrics(self) -> tuple[int, float]:
        """Backlog size and oldest unpublished age (one cheap query on the partial index)."""
        async with self.session_factory() as session:
            count, oldest = (
                await session.execute(
                    select(func.count(), func.min(OutboxEvent.created_at)).where(OutboxEvent.published_at.is_(None))
                )
            ).one()
        age = (datetime.now(UTC) - oldest).total_seconds() if oldest else 0.0
        OUTBOX_BACKLOG.set(count)
        OUTBOX_OLDEST_AGE.set(age)
        return int(count), age

    async def run(self, stop: asyncio.Event) -> None:
        """
        Publish until `stop`; back off on failure; finish the in-flight batch on shutdown (no half-marked rows).
        Metrics are refreshed by an INDEPENDENT loop: a batch stuck on a dead broker (up to OUTBOX_PUBLISH_TIMEOUT_S)
        must not freeze the backlog gauge exactly when it matters (measured: it read 0 during a Kafka outage).
        """
        metrics = asyncio.create_task(self._metrics_loop(stop))
        backoff = 0.0
        try:
            while not stop.is_set():
                try:
                    batch = await self.publish_batch()
                    backoff = 0.0 if not batch.failed else min(MAX_BACKOFF_S, max(1.0, backoff * 2))
                except Exception as exc:  # noqa: BLE001 - DB/Kafka hiccup: never crash the loop, back off, retry
                    backoff = min(MAX_BACKOFF_S, max(1.0, backoff * 2))
                    log.error("outbox.loop_error", error=type(exc).__name__, backoff_s=backoff)
                    batch = BatchResult()
                if backoff or batch.claimed == 0:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=backoff or self.settings.OUTBOX_POLL_INTERVAL_S)
        finally:
            metrics.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await metrics

    async def _metrics_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            with contextlib.suppress(Exception):  # metrics must never take the publisher down
                await self.refresh_metrics()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.settings.OUTBOX_METRICS_INTERVAL_S)
