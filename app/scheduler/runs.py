"""
PURPOSE:    The scheduler's fencing SQL. A run STARTS only by inserting its (job_name, scheduled_for) row while
            scheduler_leader still carries our epoch, and it RECORDS its outcome only under the same two conditions.
LAYER:      scheduler (persistence)
DEPENDS ON: SQLAlchemy async sessions (the app pool, NOT the lock session), scheduler.models
USED BY:    scheduler.scheduler, tests

Why both checks, in ONE statement each:
  UNIQUE (job_name, scheduled_for) + ON CONFLICT DO NOTHING -> two live leaders computing the same slot: one row.
  EXISTS (scheduler_leader WHERE epoch = mine)              -> a resumed zombie (older epoch) inserts / updates
                                                               nothing, even for a slot nobody has run yet.
All timestamps are clock_timestamp() of Postgres (one clock for every replica).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.scheduler.models import RunStatus

_START = text(
    """
    INSERT INTO scheduler_runs (id, job_name, scheduled_for, status, epoch, holder, started_at, lag_ms,
                                finished_at, error)
    SELECT CAST(:id AS uuid), CAST(:job AS text), CAST(:scheduled_for AS timestamptz), CAST(:status AS text),
           CAST(:epoch AS bigint), CAST(:holder AS text), clock_timestamp(),
           (extract(epoch FROM clock_timestamp() - CAST(:scheduled_for AS timestamptz)) * 1000)::int,
           CASE WHEN CAST(:status AS text) = 'RUNNING' THEN NULL ELSE clock_timestamp() END, CAST(:error AS text)
     WHERE EXISTS (SELECT 1 FROM scheduler_leader WHERE name = :lock AND epoch = CAST(:epoch AS bigint))
    ON CONFLICT (job_name, scheduled_for) DO NOTHING
    RETURNING id, started_at, lag_ms
    """
)
_FINISH = text(
    """
    UPDATE scheduler_runs
       SET status = :status, finished_at = clock_timestamp(),
           duration_ms = (extract(epoch FROM clock_timestamp() - started_at) * 1000)::int,
           result = CAST(:result AS jsonb), error = :error
     WHERE id = :id AND status = 'RUNNING' AND epoch = :epoch
       AND EXISTS (SELECT 1 FROM scheduler_leader WHERE name = :lock AND epoch = :epoch)
    """
)
_ABANDON = text(
    """
    UPDATE scheduler_runs
       SET status = 'ABANDONED', finished_at = clock_timestamp(),
           error = 'leader epoch ' || epoch || ' replaced by ' || CAST(:epoch AS text)
     WHERE status = 'RUNNING' AND epoch < :epoch
    RETURNING job_name
    """
)
FAILURE_STATUSES = (RunStatus.FAILED, RunStatus.TIMED_OUT, RunStatus.LOCK_LOST)
_FINAL_FOR_STREAK = (
    RunStatus.SUCCEEDED,
    RunStatus.FAILED,
    RunStatus.TIMED_OUT,
    RunStatus.LOCK_LOST,
)


@dataclass(frozen=True, slots=True)
class StartedRun:
    id: uuid.UUID
    started_at: datetime
    lag_ms: int


class RunStore:
    """Short transactions on the app pool; each method is one statement."""

    def __init__(self, factory: async_sessionmaker[AsyncSession], *, lock: str, holder: str) -> None:
        self.factory = factory
        self.lock = lock
        self.holder = holder

    async def db_now(self) -> datetime:
        async with self.factory() as session:
            value = await session.scalar(text("SELECT clock_timestamp()"))
        assert value is not None  # noqa: S101
        return value  # type: ignore[no-any-return]

    async def start(
        self,
        job: str,
        scheduled_for: datetime,
        epoch: int,
        *,
        status: RunStatus = RunStatus.RUNNING,
        error: str | None = None,
    ) -> StartedRun | None:
        """Insert the slot's row (fenced). None = the slot is taken, or our epoch is no longer current."""
        params: dict[str, Any] = {
            "id": uuid7(),
            "job": job,
            "scheduled_for": scheduled_for,
            "status": status.value,
            "epoch": epoch,
            "holder": self.holder,
            "lock": self.lock,
            "error": error,
        }
        async with self.factory() as session, session.begin():
            row = (await session.execute(_START, params)).first()
        return None if row is None else StartedRun(row.id, row.started_at, int(row.lag_ms))

    async def finish(
        self, run_id: uuid.UUID, epoch: int, status: RunStatus, result: dict[str, Any], error: str | None
    ) -> bool:
        """Record the outcome (fenced). False = we lost the epoch: the new leader owns the row (ABANDONED)."""
        params = {
            "id": run_id,
            "epoch": epoch,
            "lock": self.lock,
            "status": status.value,
            "result": json.dumps(result, default=str),
            "error": error[:500] if error else None,
        }
        async with self.factory() as session, session.begin():
            updated = (await session.execute(_FINISH, params)).rowcount  # type: ignore[attr-defined]
        return bool(updated)

    async def abandon_stale(self, epoch: int) -> list[str]:
        """On takeover: RUNNING rows of earlier epochs can never be finished by their (dead or zombie) owner."""
        async with self.factory() as session, session.begin():
            return list((await session.scalars(_ABANDON, {"epoch": epoch})).all())

    async def epoch_is_current(self, epoch: int) -> bool:
        async with self.factory() as session:
            current = await session.scalar(
                text("SELECT epoch FROM scheduler_leader WHERE name = :lock"), {"lock": self.lock}
            )
        return bool(current == epoch)

    async def previous_slot(self, job: str, before: datetime) -> datetime | None:
        async with self.factory() as session:
            return await session.scalar(  # type: ignore[no-any-return]
                text(
                    "SELECT scheduled_for FROM scheduler_runs WHERE job_name = :job AND scheduled_for < :before"
                    " ORDER BY scheduled_for DESC LIMIT 1"
                ),
                {"job": job, "before": before},
            )

    async def has_slot(self, job: str, scheduled_for: datetime) -> bool:
        async with self.factory() as session:
            found = await session.scalar(
                text("SELECT 1 FROM scheduler_runs WHERE job_name = :job AND scheduled_for = :sf"),
                {"job": job, "sf": scheduled_for},
            )
        return found is not None

    async def consecutive_failures(self, job: str, *, window: int = 20) -> int:
        """Failed runs in a row, newest first (skipped / missed / cancelled slots neither break nor extend it)."""
        async with self.factory() as session:
            statuses = (
                await session.scalars(
                    text(
                        "SELECT status FROM scheduler_runs WHERE job_name = :job AND status = ANY(:final)"
                        " ORDER BY scheduled_for DESC LIMIT :n"
                    ),
                    {"job": job, "final": [s.value for s in _FINAL_FOR_STREAK], "n": window},
                )
            ).all()
        streak = 0
        for status in statuses:
            if status not in FAILURE_STATUSES:
                break
            streak += 1
        return streak
