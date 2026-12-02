"""
PURPOSE:    Consumer-side bookkeeping tables (Phase 4a): per-aggregate high-water marks for LAST_WRITE_WINS consumers,
            the DLQ ledger (`dead_letters`: what arrived, what was acknowledged or replayed) and replay runs.
LAYER:      messaging (persistence)
DEPENDS ON: common.base.models
USED BY:    messaging.idempotent (high-water), messaging.dlq_tracker, scripts/dlq_replay.py, workers.kafka_monitor,
            migration 0015

RETENTION (ADR 0017, retention.<table> jobs): dedupe / high-water / DLQ bookkeeping must outlive every possible
redelivery: DEDUPE_RETENTION_DAYS >= the broker's longest record lifetime (retention.ms + segment.ms), checked against
the broker before every prune. ARRIVED dead letters are never pruned.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, UUIDPrimaryKeyMixin

DEAD_LETTER_STATUSES = ("ARRIVED", "ACKNOWLEDGED", "REPLAYED")


class ConsumerAggregateVersion(Base):
    """
    Highest `aggregate_version` a LAST_WRITE_WINS consumer has APPLIED per aggregate. Advanced by ONE atomic
    statement (INSERT ... ON CONFLICT DO UPDATE ... WHERE stored < new RETURNING): no row returned = STALE event.
    """

    __tablename__ = "consumer_offsets_by_aggregate"

    consumer: Mapped[str] = mapped_column(String(80), primary_key=True)
    aggregate_type: Mapped[str] = mapped_column(String(40), primary_key=True)
    aggregate_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DeadLetterRow(UUIDPrimaryKeyMixin, Base):
    """One message that arrived in a DLQ. DLQ depth = rows still ARRIVED (neither acknowledged nor replayed)."""

    __tablename__ = "dead_letters"

    dlq_topic: Mapped[str] = mapped_column(String(120), nullable=False)
    # kafka_* names: OFFSET is a reserved word in SQL (a bare `offset` column breaks hand-written queries)
    kafka_partition: Mapped[int] = mapped_column(Integer, nullable=False)
    kafka_offset: Mapped[int] = mapped_column(BigInteger, nullable=False)
    original_topic: Mapped[str | None] = mapped_column(String(120), default=None)
    event_id: Mapped[str | None] = mapped_column(String(64), default=None)  # None for undecodable poison
    event_type: Mapped[str | None] = mapped_column(String(80), default=None)
    reason: Mapped[str | None] = mapped_column(String(40), default=None)
    last_error: Mapped[str | None] = mapped_column(String(500), default=None)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    arrived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ARRIVED", server_default="ARRIVED")
    replay_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_replay_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    resolved_by: Mapped[str | None] = mapped_column(String(120), default=None)
    note: Mapped[str | None] = mapped_column(Text, default=None)

    __table_args__ = (
        CheckConstraint("status IN ('" + "', '".join(DEAD_LETTER_STATUSES) + "')", name="status"),
        # One ledger row per DLQ record: the tracker and the replay script may both record it (ON CONFLICT DO NOTHING)
        Index("uq_dead_letters_position", "dlq_topic", "kafka_partition", "kafka_offset", unique=True),
        # PERF: depth gauge + replay selection only look at unresolved rows.
        Index("ix_dead_letters_arrived", "dlq_topic", "arrived_at", postgresql_where=text("status = 'ARRIVED'")),
    )


class DlqReplay(UUIDPrimaryKeyMixin, Base):
    """One run of scripts/dlq_replay.py: who, why, with which filters, what it replayed (offsets)."""

    __tablename__ = "dlq_replays"

    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False)
    replayed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    offsets: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    __table_args__ = (CheckConstraint("length(btrim(note)) >= 3", name="note_required"),)
