"""
PURPOSE:    The job contract: ScheduledJob (name, schedule, timeouts, misfire grace, the coroutine), JobContext (what a
            job may use) and `execute_job` (per-job lock + timeout + outcome), shared by the scheduler and the
            manual scripts so both paths behave identically.
LAYER:      scheduler (application)
DEPENDS ON: scheduler.leader (job lock), scheduler.schedules, core.db_errors, SQLAlchemy
USED BY:    scheduler.scheduler, scheduler.registry, scripts/*.py (manual runs), tests

RULES for job authors (ADR 0016):
  - Idempotent and batched: a zombie may still finish a batch after losing the leadership, and a run can be retried.
  - Claim rows with FOR UPDATE SKIP LOCKED; never one long transaction across batches.
  - Check `await ctx.still_leader()` between batches and stop when it is False.
  - Use ONLY `ctx.session_factory`: every transaction it opens runs `SET LOCAL statement_timeout` and `lock_timeout`.
    asyncio cancellation alone does not stop a statement that is already running on the server.
  - External side effects only through outbox commands (ADR 0015 section 2); per-entity fan-out jobs only enqueue
    (ADR 0016 section 6).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

from app.core.config import Settings
from app.core.db_errors import sqlstate_of
from app.core.locks import AdvisoryNamespace
from app.core.logging import get_logger
from app.core.storage import StorageProvider
from app.scheduler.leader import LeaderLock, LeaderTimings, LockLostError, holding
from app.scheduler.models import RunStatus
from app.scheduler.schedules import Schedule

log = get_logger()

JobResult = dict[str, Any]
STATEMENT_CANCELED = "57014"  # statement_timeout (or a cancel request) ended the query


class TimedSession(Session):
    """Session whose every transaction starts with SET LOCAL statement_timeout / lock_timeout (from `info`)."""


@event.listens_for(TimedSession, "after_begin")
def _set_timeouts(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    statement_ms, lock_ms = session.info.get("statement_timeout_ms"), session.info.get("lock_timeout_ms")
    # SAFETY: ints from the job declaration, never user input; SET cannot take bind parameters.
    if statement_ms:
        connection.exec_driver_sql(f"SET LOCAL statement_timeout = {int(statement_ms)}")
    if lock_ms:
        connection.exec_driver_sql(f"SET LOCAL lock_timeout = {int(lock_ms)}")


def timed_session_factory(
    engine: AsyncEngine,
    *,
    statement_timeout_ms: int,
    lock_timeout_ms: int,
    info: dict[str, Any] | None = None,
) -> async_sessionmaker[AsyncSession]:
    """
    A session factory for job code: server-side limits on EVERY transaction (also after each commit). `info`: the
    process's session services (8c-3b: the container's menu-overlay bumper), so jobs bump like requests do.
    """
    return async_sessionmaker(
        engine,
        expire_on_commit=False,
        autoflush=False,
        sync_session_class=TimedSession,
        info={**(info or {}), "statement_timeout_ms": statement_timeout_ms, "lock_timeout_ms": lock_timeout_ms},
    )


async def _always() -> bool:
    return True


@dataclass(slots=True)
class JobContext:
    """Everything a job may touch. Manual scripts build one with `still_leader` always True."""

    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    storage: StorageProvider | None = None
    still_leader: Callable[[], Awaitable[bool]] = _always
    dry_run: bool = False
    extras: dict[str, Any] = field(default_factory=dict)  # injected collaborators (e.g. the dedupe invariant check)


@dataclass(frozen=True, slots=True)
class ScheduledJob:
    """
    One maintenance job.

    Params:
        timeout_s:            whole-run cap (asyncio); the running statement is cancelled server-side as well.
        grace_s:              misfire policy: a slot overdue by more than this after a leader gap is MISSED, not run.
        statement_timeout_ms: SET LOCAL per transaction (a batch); lock_timeout_ms likewise.
    """

    name: str
    schedule: Schedule
    run: Callable[[JobContext], Awaitable[JobResult]]
    timeout_s: float
    grace_s: float
    statement_timeout_ms: int = 30_000
    lock_timeout_ms: int = 2_000
    description: str = ""


@dataclass(frozen=True, slots=True)
class Outcome:
    status: RunStatus
    result: JobResult
    error: str | None = None


def job_lock(settings: Settings, job_name: str, *, timings: LeaderTimings | None = None) -> LeaderLock:
    """
    The per-job mutex (SCHEDULER_JOB namespace, key = hash of the job name) on its own direct session with
    idle_session_timeout + heartbeat: a frozen holder releases it within T, like the leader lock. Taken by the
    scheduler for every run AND by the manual script, so the two can never overlap.
    """
    return LeaderLock(
        settings.scheduler_database_url,
        name=job_name,
        namespace=AdvisoryNamespace.SCHEDULER_JOB,
        track_epoch=False,
        timings=timings or LeaderTimings.from_settings(settings),
    )


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


async def execute_job(job: ScheduledJob, ctx: JobContext, lock: LeaderLock) -> Outcome:
    """Run `job` under its lock and timeout; never raises except CancelledError (the caller is stepping down)."""
    try:
        async with holding(lock) as held:
            if not held.acquired:
                return Outcome(RunStatus.SKIPPED, {}, "job lock held elsewhere (manual run, or a previous leader)")
            try:
                result = await asyncio.wait_for(job.run(ctx), timeout=job.timeout_s)
            except TimeoutError as exc:
                return Outcome(RunStatus.TIMED_OUT, {}, f"job timeout {job.timeout_s} s: {_error(exc)}")
            except Exception as exc:  # noqa: BLE001 - every job failure is recorded, never crashes the scheduler
                status = RunStatus.TIMED_OUT if sqlstate_of(exc) == STATEMENT_CANCELED else RunStatus.FAILED
                log.warning("scheduler.job.failed", job=job.name, status=status.value, error=type(exc).__name__)
                return Outcome(status, {}, _error(exc))
            return Outcome(RunStatus.SUCCEEDED, result)
    except LockLostError as exc:
        return Outcome(RunStatus.LOCK_LOST, {}, _error(exc))
