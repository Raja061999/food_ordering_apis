"""
PURPOSE:    Transactional Outbox: domain events are written to `outbox_events` in the SAME database transaction as the
            business change (UnitOfWork.add_event -> commit), and published to Kafka later by the outbox publisher
            worker (workers/outbox_publisher.py). Also: `processed_events`, the consumer-side idempotency table.
LAYER:      messaging (persistence)
DEPENDS ON: SQLAlchemy, common.base.models, core.context, OpenTelemetry propagation
USED BY:    core.uow (default outbox writer), modules.media (files.uploaded / files.processed), workers

WHY an outbox: "commit the row AND publish to Kafka" cannot be atomic across two systems. Writing the event into the
same transaction makes it impossible to have a committed change without its event (or an event for a rolled-back
change); the publisher then delivers at-least-once. Kafka being down never fails the request: the backlog grows and
drains later (FAILURE_MODES.md). ADR 0012: polling outbox vs Debezium CDC.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from opentelemetry import propagate
from sqlalchemy import BigInteger, DateTime, Identity, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base
from app.common.ids import uuid7
from app.core.context import get_request_context


class OutboxEvent(Base):
    """One event waiting to be (or already) published. `id` IS the envelope's event_id (idempotency key)."""

    __tablename__ = "outbox_events"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy declarative attribute

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    # ORDERING: a database sequence, assigned at INSERT. Events of one aggregate come from different processes (API,
    # worker, reaper); UUIDv7 order would depend on their clocks, a sequence does not.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False, unique=True)
    topic: Mapped[str] = mapped_column(String(120), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(40), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)  # also the Kafka partition key
    # The aggregate's version AFTER the change, read from its own row in THIS transaction (ADR 0015). Nullable:
    # events of aggregates without a version column, and rows written before 0015.
    aggregate_version: Mapped[int | None] = mapped_column(BigInteger, default=None)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # request_id, trace_id and the W3C `traceparent` of the request that caused the event (trace continuity)
    headers: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    publish_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(200), default=None)

    __table_args__ = (
        # PERF: the publisher's scan ("unpublished, oldest first") and the backlog metrics touch only unpublished
        # rows; published rows (the vast majority) are never in these indexes.
        Index("ix_outbox_events_unpublished", "seq", postgresql_where=text("published_at IS NULL")),
        # PERF: "is this the oldest unpublished event of its aggregate?" (per-aggregate ordering)
        Index(
            "ix_outbox_events_unpublished_aggregate",
            "aggregate_id",
            "seq",
            postgresql_where=text("published_at IS NULL"),
        ),
    )


class ProcessedEvent(Base):
    """
    Consumer-side idempotency: (consumer, event_id) inserted in the SAME transaction as the consumer's side effect.
    A redelivered event finds its row and is skipped; a crash before COMMIT leaves no row, so it is processed again.
    """

    __tablename__ = "processed_events"

    consumer: Mapped[str] = mapped_column(String(80), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    """A domain event buffered on the UnitOfWork (`uow.add_event(...)`) until COMMIT."""

    topic: str
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    schema_version: int = 1
    event_id: uuid.UUID = field(default_factory=uuid7)
    # RULE: read from the aggregate's OWN version column in the producing transaction, which therefore holds the
    # aggregate's row lock (ADR 0009 producer rule: seq order == commit order). Use `next_aggregate_version`.
    aggregate_version: int | None = None
    # Trace context to publish with (default: the writing request's). A provider notification uses the trace of the
    # checkout that created the payment, so one checkout stays ONE trace across processes (5b-2).
    headers: dict[str, str] | None = None


def next_aggregate_version(aggregate: Any, attribute: str = "event_version") -> int:
    """
    Advance the aggregate's own version and return it, for `OutboxMessage.aggregate_version`.

    SAFETY: call it only in the transaction that holds the aggregate's row lock (SELECT ... FOR UPDATE / UPDATE): two
    writers then serialize, so versions AND outbox `seq` follow commit order (ADR 0009 producer rule, ADR 0015).
    """
    version = int(getattr(aggregate, attribute) or 0) + 1
    setattr(aggregate, attribute, version)
    return version


def current_trace_headers() -> dict[str, str]:
    """request_id / trace_id from the request context + the W3C trace context of the CURRENT span."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)  # traceparent (+ tracestate / baggage when present)
    ctx = get_request_context()
    if ctx is not None:
        carrier["request_id"] = ctx.request_id
        if ctx.trace_id:
            carrier["trace_id"] = ctx.trace_id
    return carrier


async def write_outbox_events(session: AsyncSession, events: Sequence[Any]) -> None:
    """UnitOfWork outbox writer: one row per buffered OutboxMessage, inside the caller's open transaction."""
    current = current_trace_headers()
    for event in events:
        if not isinstance(event, OutboxMessage):
            raise TypeError(f"unsupported event type for the outbox: {type(event).__name__}")
        headers = event.headers if event.headers is not None else current
        session.add(
            OutboxEvent(
                id=event.event_id,
                topic=event.topic,
                aggregate_type=event.aggregate_type,
                aggregate_id=event.aggregate_id,
                event_type=event.event_type,
                schema_version=event.schema_version,
                aggregate_version=event.aggregate_version,
                payload=event.payload,
                headers=headers,
            )
        )
    await session.flush()
