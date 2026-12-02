"""
PURPOSE:    The leader's loop: every tick, read the DB clock, decide per job whether its latest slot runs, is skipped
            (overlap), is MISSED (misfire policy) or is already owned; start runs through the fenced RunStore and the
            per-job lock; record outcomes and metrics.
LAYER:      scheduler (application)
DEPENDS ON: scheduler.leader, scheduler.runs, scheduler.jobs, scheduler.schedules, core.metrics
USED BY:    workers.scheduler (as the `lead` coroutine of LeaderLock.run), tests

Per slot, in order:
  1. Already decided locally / a row exists                -> nothing (restart- and replica-safe).
  2. Previous run of this job still running in-process     -> SKIPPED row ("overlap"), never a second instance.
  3. Overdue by more than the job's grace (leader gap)     -> MISSED row + scheduler_missed_runs_total (+ the slots
                                                              strictly in between); never replay N missed runs.
  4. Otherwise: ensure() (live lock check) -> fenced INSERT (UNIQUE slot + current epoch) -> run under the job lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from app.core.logging import get_logger
from app.core.metrics import (
    SCHEDULER_JOB_CONSECUTIVE_FAILURES,
    SCHEDULER_JOB_DURATION,
    SCHEDULER_JOB_LAG,
    SCHEDULER_JOB_RUNS,
    SCHEDULER_MISSED_RUNS,
)
from app.scheduler.jobs import JobContext, Outcome, ScheduledJob, execute_job
from app.scheduler.leader import LeaderLock
from app.scheduler.models import RunStatus
from app.scheduler.runs import RunStore, StartedRun
from app.scheduler.schedules import Slot, missed_between

log = get_logger()

StillLeader = Callable[[], Awaitable[bool]]
ContextFactory = Callable[[ScheduledJob, StillLeader], JobContext]


class Scheduler:
    """
    PATTERN:      Template-free orchestrator over Strategy schedules; fencing via a unique slot row + lock epoch.
    WHY:          The lock elects ONE leader most of the time; the slot row makes "two leaders for a moment" (a zombie
                  waking up, a partition) harmless: a slot runs at most once, and a stale epoch writes nothing.
    HOW TO EXTEND: add a ScheduledJob to scheduler.registry; nothing here changes. Cron-style schedules = a new
                  Schedule strategy (ADR 0016 section 5).
    USED BY:      workers.scheduler, tests/integration/test_scheduler_runs.py.
    """

    def __init__(
        self,
        jobs: Sequence[ScheduledJob],
        *,
        store: RunStore,
        context_for: ContextFactory,
        lock_for: Callable[[ScheduledJob], LeaderLock],
        tick_s: float = 1.0,
    ) -> None:
        names = [j.name for j in jobs]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate job names: {names}")
        self.jobs = list(jobs)
        self.store = store
        self.context_for = context_for
        self.lock_for = lock_for
        self.tick_s = tick_s
        self.running: dict[str, asyncio.Task[None]] = {}
        self._decided: dict[str, datetime] = {}

    # ------------------------------------------------------------------ the lead coroutine
    async def lead(self, leader: LeaderLock) -> None:
        """Runs while `leader` holds the lock; LeaderLock.run cancels it on step-down (jobs are child tasks)."""
        epoch = leader.epoch
        if epoch is None:
            raise RuntimeError("the scheduler needs an epoch-tracking leader lock")
        self._decided.clear()
        abandoned = await self.store.abandon_stale(epoch)
        if abandoned:
            log.warning("scheduler.runs.abandoned", epoch=epoch, jobs=sorted(set(abandoned)))
        log.info("scheduler.leading", epoch=epoch, jobs=[j.name for j in self.jobs])
        try:
            while leader.is_leader:
                now = await self.store.db_now()
                for job in self.jobs:
                    if not leader.is_leader:
                        return
                    await self._consider(job, now, leader, epoch)
                await asyncio.sleep(self.tick_s)
        finally:
            await self._cancel_running()
            # a standby must not keep exporting the gauges of its old leadership (false alerts after failover)
            for job in self.jobs:
                SCHEDULER_JOB_CONSECUTIVE_FAILURES.labels(job_name=job.name).set(0)

    async def _cancel_running(self) -> None:
        tasks = [t for t in self.running.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)
        self.running.clear()

    # ------------------------------------------------------------------ one job, one tick
    async def _consider(self, job: ScheduledJob, now: datetime, leader: LeaderLock, epoch: int) -> None:
        slot = job.schedule.latest(job.name, now)
        if self._decided.get(job.name) == slot.scheduled_for:
            return
        task = self.running.get(job.name)
        if task is not None and not task.done():
            self._decided[job.name] = slot.scheduled_for
            if await self.store.start(
                job.name, slot.scheduled_for, epoch, status=RunStatus.SKIPPED, error="previous run still running"
            ):
                SCHEDULER_JOB_RUNS.labels(job_name=job.name, outcome="skipped_overlap").inc()
                log.warning("scheduler.job.overlap_skipped", job=job.name, scheduled_for=slot.scheduled_for.isoformat())
            return
        if await self.store.has_slot(job.name, slot.scheduled_for):
            self._decided[job.name] = slot.scheduled_for
            return
        previous = await self.store.previous_slot(job.name, slot.scheduled_for)
        gap = missed_between(job.schedule, previous, slot)
        overdue_s = (now - slot.scheduled_for).total_seconds()
        if overdue_s > job.grace_s:
            await self._misfire(job, slot, epoch, previous, gap, overdue_s)
            return
        if not await leader.ensure():  # live lock check right before starting work
            return
        started = await self.store.start(job.name, slot.scheduled_for, epoch)
        self._decided[job.name] = slot.scheduled_for
        if started is None:
            SCHEDULER_JOB_RUNS.labels(job_name=job.name, outcome="fenced").inc()
            log.info("scheduler.job.slot_taken", job=job.name, scheduled_for=slot.scheduled_for.isoformat())
            return
        if gap:
            SCHEDULER_MISSED_RUNS.labels(job_name=job.name).inc(gap)
        self.running[job.name] = asyncio.create_task(
            self._execute(job, slot, started, epoch, leader), name=f"job:{job.name}"
        )

    async def _misfire(
        self, job: ScheduledJob, slot: Slot, epoch: int, previous: datetime | None, gap: int, overdue_s: float
    ) -> None:
        self._decided[job.name] = slot.scheduled_for
        if previous is None:
            return  # first deployment of this job: nothing was missed; wait for the next slot
        error = f"overdue {overdue_s:.0f} s > grace {job.grace_s:.0f} s (misfire policy)"
        if await self.store.start(job.name, slot.scheduled_for, epoch, status=RunStatus.MISSED, error=error):
            SCHEDULER_MISSED_RUNS.labels(job_name=job.name).inc(1 + gap)
            log.warning("scheduler.job.missed", job=job.name, slots=1 + gap, overdue_s=round(overdue_s))

    async def _execute(
        self, job: ScheduledJob, slot: Slot, started: StartedRun, epoch: int, leader: LeaderLock
    ) -> None:
        SCHEDULER_JOB_LAG.labels(job_name=job.name).observe(max(0, started.lag_ms) / 1000)

        async def still_leader() -> bool:
            return leader.is_leader and await self.store.epoch_is_current(epoch)

        ctx = self.context_for(job, still_leader)
        t0 = time.monotonic()
        try:
            outcome = await execute_job(job, ctx, self.lock_for(job))
        except asyncio.CancelledError:
            # stepping down / shutting down: record it if the epoch is still ours (bounded, best effort), re-raise
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.store.finish(started.id, epoch, RunStatus.CANCELLED, {}, "scheduler stepped down"), 1.0
                )
            SCHEDULER_JOB_RUNS.labels(job_name=job.name, outcome="cancelled").inc()
            raise
        await self._record(job, started, epoch, outcome, time.monotonic() - t0)

    async def _record(self, job: ScheduledJob, started: StartedRun, epoch: int, outcome: Outcome, took: float) -> None:
        recorded = await self.store.finish(started.id, epoch, outcome.status, outcome.result, outcome.error)
        label = outcome.status.value.lower() if outcome.status is not RunStatus.SKIPPED else "skipped_locked"
        SCHEDULER_JOB_RUNS.labels(job_name=job.name, outcome=label if recorded else "fenced").inc()
        SCHEDULER_JOB_DURATION.labels(job_name=job.name).observe(took)
        if not recorded:
            log.warning("scheduler.job.outcome_fenced", job=job.name, epoch=epoch, status=outcome.status.value)
            return
        streak = await self.store.consecutive_failures(job.name)
        SCHEDULER_JOB_CONSECUTIVE_FAILURES.labels(job_name=job.name).set(streak)
        log.info(
            "scheduler.job.finished",
            job=job.name,
            status=outcome.status.value,
            took_s=round(took, 3),
            lag_ms=started.lag_ms,
            result=outcome.result,
        )
