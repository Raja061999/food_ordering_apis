"""
PURPOSE:    A REAL scheduler-leader process for the kill -9 / SIGSTOP takeover tests. State changes are printed as
            `@@<EVENT> <value>` lines.
              mode "tick"      - while leader, a "job" every 50 ms: `ensure()` (live lock check) then one INSERT into
                                 leader_ticks stamped with the wall time the job STARTED.
              mode "scheduler" - the REAL Scheduler (fenced runs, job locks) with one 1 s job that inserts a tick
                                 (label, epoch) if `ctx.still_leader()`.
LAYER:      tests
Usage:      python -m tests.integration.leader_worker <dsn> <lock_name> <label> <idle_s> <hb_s> <hb_timeout_s> <retry_s>
            [tick|scheduler]
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import timedelta

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.scheduler.jobs import JobContext, JobResult, ScheduledJob
from app.scheduler.leader import LeaderLock, LeaderTimings
from app.scheduler.runtime import build_scheduler
from app.scheduler.schedules import Every
from tests.conftest import make_settings


def emit(event: str, value: object = "") -> None:
    print(f"@@{event} {value}", flush=True)  # noqa: T201 - the parent test reads these lines


def tick_job(label: str) -> ScheduledJob:
    """1 s job: one tick per run while still leader (fenced by the epoch check between "batches")."""

    async def run(ctx: JobContext) -> JobResult:
        if not await ctx.still_leader():
            return {"ticked": False}
        async with ctx.session_factory() as session, session.begin():
            await session.execute(
                text("INSERT INTO leader_ticks (worker, started_at) VALUES (:w, clock_timestamp())"), {"w": label}
            )
        return {"ticked": True}

    return ScheduledJob(
        name="test.tick", schedule=Every(timedelta(seconds=1), jitter=0), run=run, timeout_s=5, grace_s=3600
    )


async def watch(lock: LeaderLock) -> None:
    seen = 0
    while True:
        if len(lock.step_downs) > seen:
            seen = len(lock.step_downs)
            emit("STEPPED_DOWN", lock.step_downs[-1])
        await asyncio.sleep(0.01)


async def run_tick(lock: LeaderLock, dsn: str, label: str) -> None:
    job_conn = await asyncpg.connect(dsn)  # jobs use their OWN connection, never the lock session

    async def lead(held: LeaderLock) -> None:
        emit("LEADER", held.backend_pid)
        while True:
            if await held.ensure():
                started = time.time()
                await job_conn.execute(
                    "INSERT INTO leader_ticks (worker, started_at) VALUES ($1, to_timestamp($2))", label, started
                )
            await asyncio.sleep(0.05)

    await lock.run(asyncio.Event(), lead)


async def run_scheduler(dsn: str, name: str, label: str, timings: LeaderTimings) -> None:
    settings = make_settings(
        DATABASE_URL=dsn.replace("postgresql://", "postgresql+asyncpg://", 1),
        SCHEDULER_HEARTBEAT_INTERVAL_S=timings.heartbeat_interval_s,
        SCHEDULER_HEARTBEAT_TIMEOUT_S=timings.heartbeat_timeout_s,
        SCHEDULER_LOCK_IDLE_TIMEOUT_S=timings.idle_timeout_s,
        SCHEDULER_STANDBY_RETRY_S=timings.standby_retry_s,
        SCHEDULER_TICK_S=0.05,
    )
    engine = create_async_engine(settings.DATABASE_URL.get_secret_value())
    leader, scheduler = build_scheduler(
        settings, engine, async_sessionmaker(engine), storage=None, jobs=[tick_job(label)], lock_name=name
    )

    async def lead(held: LeaderLock) -> None:
        emit("LEADER", f"{held.backend_pid} {held.epoch}")
        await scheduler.lead(held)

    watcher = asyncio.create_task(watch(leader))
    try:
        await leader.run(asyncio.Event(), lead)
    finally:
        watcher.cancel()


async def main(dsn: str, name: str, label: str, idle: str, hb: str, hb_timeout: str, retry: str, mode: str) -> None:
    timings = LeaderTimings(
        heartbeat_interval_s=float(hb),
        heartbeat_timeout_s=float(hb_timeout),
        idle_timeout_s=float(idle),
        standby_retry_s=float(retry),
    )
    emit("STARTED")
    if mode == "scheduler":
        await run_scheduler(dsn, name, label, timings)
        return
    lock = LeaderLock(dsn, name=name, timings=timings)
    watcher = asyncio.create_task(watch(lock))
    try:
        await run_tick(lock, dsn, label)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    args = sys.argv[1:9]
    asyncio.run(main(*args, *(["tick"] if len(args) == 7 else [])))
