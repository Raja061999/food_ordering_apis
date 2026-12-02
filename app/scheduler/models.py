"""
PURPOSE:    Scheduler bookkeeping: `scheduler_leader` (the fencing epoch per leader lock) and `scheduler_runs` (one row
            per (job, scheduled_for) slot: who ran it, under which epoch, the outcome).
LAYER:      scheduler (persistence)
DEPENDS ON: common.base.models
USED BY:    scheduler.leader (epoch bump), scheduler.runs (RunStore), retention (scheduler_runs pruned after 30 d),
            migration 0016

RULE: a run exists only if its row was INSERTED (UNIQUE (job_name, scheduled_for), ON CONFLICT DO NOTHING) under the
      current epoch. Two leaders computing the same slot -> exactly one row -> exactly one execution.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base
from app.common.ids import uuid7


class RunStatus(StrEnum):
    """Lifecycle of a scheduler_runs row. RUNNING is the only non-final state."""

    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"  # job timeout (asyncio) or statement_timeout (57014)
    CANCELLED = "CANCELLED"  # the leader stepped down / shut down mid-run
    LOCK_LOST = "LOCK_LOST"  # the per-job lock failed its heartbeat mid-run
    ABANDONED = "ABANDONED"  # still RUNNING under an older epoch when a new leader took over
    SKIPPED = "SKIPPED"  # overlap (still running) or the job lock is held (manual run / zombie)
    MISSED = "MISSED"  # misfire policy: overdue past the grace after a leader gap; not run


class SchedulerLeader(Base):
    """One row per leader lock; `epoch` += 1 on every acquisition, on the lock session itself."""

    __tablename__ = "scheduler_leader"

    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    holder: Mapped[str] = mapped_column(String(120), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SchedulerRun(Base):
    """One slot of one job. `id` is UUIDv7 (time-ordered: retention prunes by PK range)."""

    __tablename__ = "scheduler_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    job_name: Mapped[str] = mapped_column(String(80), nullable=False)
    # UTC instant of the slot (DB clock; interval jobs include their deterministic jitter)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    holder: Mapped[str] = mapped_column(String(120), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    lag_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    error: Mapped[str | None] = mapped_column(String(500), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('" + "', '".join(RunStatus) + "')", name="status"),
        # FENCE: one row per slot. Also serves "latest runs of a job" (consecutive failures, previous slot).
        Index("uq_scheduler_runs_slot", "job_name", "scheduled_for", unique=True),
        # PERF: takeover marks earlier-epoch RUNNING rows ABANDONED; only RUNNING rows are in this index.
        Index("ix_scheduler_runs_running", "epoch", postgresql_where=text("status = 'RUNNING'")),
    )
