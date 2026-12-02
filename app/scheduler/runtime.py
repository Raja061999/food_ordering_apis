"""
PURPOSE:    Wiring: the leader lock + Scheduler for the worker, and `run_manually` for the ops scripts. Both paths run a
            job through `execute_job` under the SAME per-job advisory lock, so a manual and a scheduled run of one job
            can never overlap.
LAYER:      scheduler (composition)
DEPENDS ON: scheduler.*, core.config, core.storage, SQLAlchemy engine
USED BY:    workers.scheduler, scripts/{cleanup_uploads,reap_processing,release_expired_coupons,
            verify_coupon_counters,prune}.py
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import Settings
from app.core.storage import StorageProvider
from app.scheduler.jobs import JobContext, Outcome, ScheduledJob, execute_job, job_lock, timed_session_factory
from app.scheduler.leader import LeaderLock
from app.scheduler.registry import build_jobs, job_named
from app.scheduler.runs import RunStore
from app.scheduler.scheduler import Scheduler

LEADER_LOCK_NAME = "scheduler"


def job_context(
    settings: Settings,
    engine: AsyncEngine,
    job: ScheduledJob,
    *,
    storage: StorageProvider | None,
    still_leader: Callable[[], Awaitable[bool]] | None = None,
    dry_run: bool = False,
    info: dict[str, Any] | None = None,
) -> JobContext:
    factory = timed_session_factory(
        engine, statement_timeout_ms=job.statement_timeout_ms, lock_timeout_ms=job.lock_timeout_ms, info=info
    )
    ctx = JobContext(settings=settings, session_factory=factory, storage=storage, dry_run=dry_run)
    if still_leader is not None:
        ctx.still_leader = still_leader
    return ctx


def build_scheduler(
    settings: Settings,
    engine: AsyncEngine,
    session_factory: async_sessionmaker,  # type: ignore[type-arg]
    *,
    storage: StorageProvider | None,
    jobs: Sequence[ScheduledJob] | None = None,
    lock_name: str = LEADER_LOCK_NAME,
) -> tuple[LeaderLock, Scheduler]:
    """The leader lock and the Scheduler whose `lead` runs while that lock is held."""
    leader = LeaderLock.from_settings(settings, name=lock_name)
    store = RunStore(session_factory, lock=lock_name, holder=leader.holder)
    scheduler = Scheduler(
        jobs if jobs is not None else build_jobs(settings),
        store=store,
        context_for=lambda job, still: job_context(
            settings, engine, job, storage=storage, still_leader=still, info=dict(session_factory.kw.get("info") or {})
        ),
        lock_for=lambda job: job_lock(settings, job.name),
        tick_s=settings.SCHEDULER_TICK_S,
    )
    return leader, scheduler


async def run_manually(
    settings: Settings,
    engine: AsyncEngine,
    job_name: str,
    *,
    storage: StorageProvider | None = None,
    dry_run: bool = False,
    info: dict[str, Any] | None = None,
) -> Outcome:
    """One run of a registered job, outside the schedule (ops). SKIPPED if the scheduler is running it now."""
    job = job_named(settings, job_name)
    ctx = job_context(settings, engine, job, storage=storage, dry_run=dry_run, info=info)
    return await execute_job(job, ctx, job_lock(settings, job.name))
