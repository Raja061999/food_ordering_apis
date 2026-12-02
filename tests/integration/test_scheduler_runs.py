"""Phase 4b scheduler on a REAL Postgres: fencing, overlap, misfires, timeouts, job locks.
- two leaders forced onto the SAME slot: exactly one scheduler_runs row and one execution;
- a stale epoch (resumed zombie) inserts nothing and cannot record an outcome; takeover marks it ABANDONED;
- a run still going when the next slot is due: SKIPPED, never two instances;
- a crash is recorded FAILED and the next slot runs (consecutive-failure gauge 1 -> 0);
- misfire: after a gap, the latest slot runs ONCE within the grace (missed slots counted), MISSED beyond it;
- statement_timeout (SET LOCAL from the job) and the job timeout both cancel pg_sleep ON THE SERVER;
- the per-job lock: a held lock = SKIPPED; a manual run while the job is running = SKIPPED.
No fixed sleeps: every wait polls a condition with a bound.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import asyncpg
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.scheduler.jobs import JobContext, JobResult, ScheduledJob, execute_job, job_lock
from app.scheduler.leader import LeaderLock, LeaderTimings, holding
from app.scheduler.models import RunStatus
from app.scheduler.runs import RunStore
from app.scheduler.runtime import job_context, run_manually
from app.scheduler.scheduler import Scheduler
from app.scheduler.schedules import Every
from tests.conftest import ScratchDb, make_settings
from tests.integration.kafka_support import wait_until

pytestmark = pytest.mark.db

FAST = LeaderTimings(heartbeat_interval_s=0.2, heartbeat_timeout_s=0.3, idle_timeout_s=1.5, standby_retry_s=0.2)
LOCK = "scheduler"


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


@dataclass
class Env:
    settings: Settings
    engine: AsyncEngine
    factory: async_sessionmaker[AsyncSession]
    admin: asyncpg.Connection

    async def runs(self, job: str) -> list[asyncpg.Record]:
        return list(
            await self.admin.fetch(
                "SELECT status, epoch, error, result, scheduled_for FROM scheduler_runs WHERE job_name = $1"
                " ORDER BY scheduled_for, created_at",
                job,
            )
        )

    async def set_epoch(self, epoch: int) -> None:
        await self.admin.execute(
            "INSERT INTO scheduler_leader (name, epoch, holder, acquired_at) VALUES ($1, $2, 'test', now())"
            " ON CONFLICT (name) DO UPDATE SET epoch = EXCLUDED.epoch",
            LOCK,
            epoch,
        )


@pytest.fixture
async def env(scratch_db: ScratchDb) -> AsyncIterator[Env]:
    settings = make_settings(
        DATABASE_URL=scratch_db.app_url,
        SCHEDULER_HEARTBEAT_INTERVAL_S=FAST.heartbeat_interval_s,
        SCHEDULER_HEARTBEAT_TIMEOUT_S=FAST.heartbeat_timeout_s,
        SCHEDULER_LOCK_IDLE_TIMEOUT_S=FAST.idle_timeout_s,
        SCHEDULER_STANDBY_RETRY_S=FAST.standby_retry_s,
        SCHEDULER_TICK_S=0.05,
    )
    admin = await asyncpg.connect(_plain(scratch_db.admin_url))
    await admin.execute("TRUNCATE scheduler_runs, scheduler_leader")
    engine = create_async_engine(scratch_db.app_url)
    try:
        yield Env(settings, engine, async_sessionmaker(engine, expire_on_commit=False), admin)
    finally:
        await engine.dispose()
        await admin.close()


@dataclass
class FakeLeader:
    """Stands in for LeaderLock: `epoch` is whatever the test forces (two 'leaders' at once, or a zombie)."""

    epoch: int
    is_leader: bool = True
    holder: str = "fake"
    ensures: int = 0

    async def ensure(self) -> bool:
        self.ensures += 1
        return self.is_leader


@dataclass
class Probe:
    """Counts executions and the maximum concurrency of a job body."""

    calls: int = 0
    active: int = 0
    max_active: int = 0
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    fail_first: int = 0

    def body(self, *, wait_gate: bool = False) -> Callable[[JobContext], Awaitable[JobResult]]:
        async def run(ctx: JobContext) -> JobResult:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                if self.calls <= self.fail_first:
                    raise RuntimeError(f"boom {self.calls}")
                if wait_gate:
                    await self.gate.wait()
                return {"call": self.calls}
            finally:
                self.active -= 1

        return run


def _name() -> str:
    return f"test.job.{uuid.uuid4().hex[:8]}"


def _job(name: str, run: Callable[[JobContext], Awaitable[JobResult]], **kw: Any) -> ScheduledJob:
    every = kw.pop("every", timedelta(seconds=1))
    return ScheduledJob(
        name=name,
        schedule=Every(every, jitter=0),
        run=run,
        timeout_s=kw.pop("timeout_s", 10),
        grace_s=kw.pop("grace_s", 3600 * 2),
        **kw,
    )


def _scheduler(env: Env, jobs: list[ScheduledJob]) -> Scheduler:
    return Scheduler(
        jobs,
        store=RunStore(env.factory, lock=LOCK, holder="test"),
        context_for=lambda job, still: job_context(env.settings, env.engine, job, storage=None, still_leader=still),
        lock_for=lambda job: job_lock(env.settings, job.name, timings=FAST),
        tick_s=0.05,
    )


class Leading:
    """Run `scheduler.lead(leader)` in the background; stop cancels it (like a step-down)."""

    def __init__(self, scheduler: Scheduler, leader: object) -> None:
        self.task = asyncio.create_task(scheduler.lead(cast(LeaderLock, leader)))

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ---------------------------------------------------------------------------------------------- fencing
async def test_two_leaders_on_the_same_slot_give_one_row_and_one_execution(env: Env) -> None:
    await env.set_epoch(5)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(), every=timedelta(hours=1))  # the latest hourly slot, well inside the grace
    a, b = _scheduler(env, [job]), _scheduler(env, [job])
    runs = [Leading(a, FakeLeader(5)), Leading(b, FakeLeader(5))]  # both "leaders", same epoch, same slot
    try:

        async def finished() -> bool:
            rows = await env.runs(name)
            return bool(rows) and all(r["status"] != "RUNNING" for r in rows)

        await wait_until(finished, within_s=10)
        await wait_until(lambda: _decided(a, b, name), within_s=5)  # both looked at the slot
    finally:
        for r in runs:
            await r.stop()
    rows = await env.runs(name)
    assert [r["status"] for r in rows] == ["SUCCEEDED"]
    assert probe.calls == 1


async def _decided(a: Scheduler, b: Scheduler, name: str) -> bool:
    return name in a._decided and name in b._decided


async def test_a_stale_epoch_writes_nothing_and_takeover_abandons_its_run(env: Env) -> None:
    await env.set_epoch(7)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(), every=timedelta(hours=1))
    zombie = _scheduler(env, [job])
    before = _sample("scheduler_job_runs_total", {"job_name": name, "outcome": "fenced"})
    run = Leading(zombie, FakeLeader(6))  # woke up with the PREVIOUS epoch
    try:
        await wait_until(lambda: _one_decided(zombie, name), within_s=5)
    finally:
        await run.stop()
    assert await env.runs(name) == [] and probe.calls == 0
    assert _sample("scheduler_job_runs_total", {"job_name": name, "outcome": "fenced"}) == before + 1

    # a run started under epoch 7 cannot record its outcome once epoch 8 exists; the new leader abandons it
    store = RunStore(env.factory, lock=LOCK, holder="test")
    slot = job.schedule.latest(name, await store.db_now())
    started = await store.start(name, slot.scheduled_for, 7)
    assert started is not None
    await env.set_epoch(8)
    assert not await store.finish(started.id, 7, RunStatus.SUCCEEDED, {}, None)
    assert await store.abandon_stale(8) == [name]
    rows = await env.runs(name)
    assert [(r["status"], r["epoch"]) for r in rows] == [("ABANDONED", 7)]
    assert "replaced by 8" in rows[0]["error"]


async def _one_decided(s: Scheduler, name: str) -> bool:
    return name in s._decided


async def test_real_takeover_bumps_the_epoch_and_abandons_older_running_rows(env: Env) -> None:
    await env.set_epoch(3)
    name = _name()
    job = _job(name, Probe().body(), every=timedelta(hours=1))
    store = RunStore(env.factory, lock=LOCK, holder="old")
    started = await store.start(name, job.schedule.latest(name, await store.db_now()).scheduled_for, 3)
    assert started is not None
    leader = LeaderLock(env.settings.scheduler_database_url, name=LOCK, timings=FAST)
    try:
        assert await leader.try_acquire()
        assert leader.epoch == 4
        assert _sample("scheduler_lock_epoch", {"lock": LOCK}) == 4
        run = Leading(_scheduler(env, []), leader)
        await wait_until(lambda: _status_is(env, name, "ABANDONED"), within_s=5)
        await run.stop()
    finally:
        await leader.release()


async def _status_is(env: Env, name: str, status: str) -> bool:
    rows = await env.runs(name)
    return bool(rows) and rows[0]["status"] == status


# ---------------------------------------------------------------------------------------------- overlap / crash
async def test_a_run_still_going_makes_the_next_slot_skip_never_overlap(env: Env) -> None:
    await env.set_epoch(1)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(wait_gate=True), every=timedelta(seconds=1))
    run = Leading(_scheduler(env, [job]), FakeLeader(1))
    try:

        async def skipped() -> bool:
            return any(r["status"] == "SKIPPED" for r in await env.runs(name))

        await wait_until(skipped, within_s=10)
        probe.gate.set()

        async def succeeded() -> bool:
            return any(r["status"] == "SUCCEEDED" for r in await env.runs(name))

        await wait_until(succeeded, within_s=10)
    finally:
        await run.stop()
    rows = await env.runs(name)
    assert probe.max_active == 1
    assert {r["error"] for r in rows if r["status"] == "SKIPPED"} == {"previous run still running"}


async def test_a_crash_is_recorded_and_the_next_slot_still_runs(env: Env) -> None:
    await env.set_epoch(1)
    name, probe = _name(), Probe(fail_first=1)
    job = _job(name, probe.body(), every=timedelta(seconds=1))
    run = Leading(_scheduler(env, [job]), FakeLeader(1))
    try:

        async def failed_then_ok() -> bool:
            statuses = [r["status"] for r in await env.runs(name)]
            return "FAILED" in statuses and "SUCCEEDED" in statuses[statuses.index("FAILED") :]

        await wait_until(failed_then_ok, within_s=10)
    finally:
        await run.stop()
    rows = await env.runs(name)
    failed = next(r for r in rows if r["status"] == "FAILED")
    assert failed["error"] == "RuntimeError: boom 1"
    assert _sample("scheduler_job_consecutive_failures", {"job_name": name}) == 0  # reset by the success


# ---------------------------------------------------------------------------------------------- misfires
async def _seed_previous(env: Env, job: ScheduledJob, slots_back: int) -> None:
    store = RunStore(env.factory, lock=LOCK, holder="before-the-gap")
    latest = job.schedule.latest(job.name, await store.db_now())
    assert isinstance(job.schedule, Every)
    old = job.schedule.at(job.name, latest.index - slots_back)
    started = await store.start(job.name, old.scheduled_for, 1)
    assert started is not None
    assert await store.finish(started.id, 1, RunStatus.SUCCEEDED, {}, None)


async def test_misfire_within_the_grace_runs_once_and_counts_the_gap(env: Env) -> None:
    await env.set_epoch(1)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(), every=timedelta(hours=1), grace_s=7200)
    await _seed_previous(env, job, slots_back=5)  # leader gap: 4 slots never ran
    before = _sample("scheduler_missed_runs_total", {"job_name": name})
    run = Leading(_scheduler(env, [job]), FakeLeader(1))
    try:
        await wait_until(lambda: _count_status(env, name, "SUCCEEDED", 2), within_s=10)
    finally:
        await run.stop()
    assert probe.calls == 1  # ONE catch-up run, never 5
    assert _sample("scheduler_missed_runs_total", {"job_name": name}) == before + 4


async def test_misfire_beyond_the_grace_is_missed_not_run(env: Env) -> None:
    await env.set_epoch(1)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(), every=timedelta(hours=1), grace_s=0)
    await _seed_previous(env, job, slots_back=3)
    before = _sample("scheduler_missed_runs_total", {"job_name": name})
    run = Leading(_scheduler(env, [job]), FakeLeader(1))
    try:
        await wait_until(lambda: _count_status(env, name, "MISSED", 1), within_s=10)
    finally:
        await run.stop()
    assert probe.calls == 0
    assert _sample("scheduler_missed_runs_total", {"job_name": name}) == before + 3  # the latest + 2 in between
    missed = [r for r in await env.runs(name) if r["status"] == "MISSED"]
    assert "misfire policy" in missed[0]["error"]


async def _count_status(env: Env, name: str, status: str, n: int) -> bool:
    return sum(1 for r in await env.runs(name) if r["status"] == status) >= n


# ---------------------------------------------------------------------------------------------- timeouts
async def _active_sleep(admin: asyncpg.Connection, pid: int) -> bool:
    return bool(
        await admin.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE pid = $1 AND state = 'active' AND query LIKE '%pg_sleep%'", pid
        )
    )


async def test_statement_timeout_from_the_job_cancels_the_query_on_the_server(env: Env) -> None:
    pids: list[int] = []

    async def slow(ctx: JobContext) -> JobResult:
        async with ctx.session_factory() as session, session.begin():
            pids.append(int(await session.scalar(text("SELECT pg_backend_pid()")) or 0))
            assert await session.scalar(text("SHOW statement_timeout")) == "300ms"
            assert await session.scalar(text("SHOW lock_timeout")) == "200ms"
            await session.execute(text("SELECT pg_sleep(30)"))
        return {}

    job = _job(_name(), slow, timeout_s=20, statement_timeout_ms=300, lock_timeout_ms=200)
    t0 = time.monotonic()
    outcome = await execute_job(
        job, job_context(env.settings, env.engine, job, storage=None), job_lock(env.settings, job.name, timings=FAST)
    )
    took = time.monotonic() - t0
    assert outcome.status is RunStatus.TIMED_OUT
    assert outcome.error is not None and "QueryCanceled" in outcome.error  # 57014 raised by the SERVER
    assert took < 5
    assert not await _active_sleep(env.admin, pids[0])


async def test_job_timeout_cancels_the_running_statement_server_side(env: Env) -> None:
    pids: list[int] = []
    started = asyncio.Event()

    async def slow(ctx: JobContext) -> JobResult:
        async with ctx.session_factory() as session, session.begin():
            pids.append(int(await session.scalar(text("SELECT pg_backend_pid()")) or 0))
            started.set()
            await session.execute(text("SELECT pg_sleep(30)"))
        return {}

    job = _job(_name(), slow, timeout_s=0.7, statement_timeout_ms=60_000)
    lock = job_lock(env.settings, job.name, timings=FAST)
    run = asyncio.create_task(execute_job(job, job_context(env.settings, env.engine, job, storage=None), lock))
    await wait_until(lambda: _flag(started), within_s=5)
    await wait_until(lambda: _active_sleep(env.admin, pids[0]), within_s=5)  # really running on the server
    outcome = await asyncio.wait_for(run, timeout=10)
    assert outcome.status is RunStatus.TIMED_OUT and "job timeout" in (outcome.error or "")
    # asyncio cancelled the coroutine; the SERVER statement must be gone too (asyncpg sends a cancel request)
    await wait_until(lambda: _not(_active_sleep(env.admin, pids[0])), within_s=3)


async def _flag(event: asyncio.Event) -> bool:
    return event.is_set()


async def _not(check: Awaitable[bool]) -> bool:
    return not await check


# ---------------------------------------------------------------------------------------------- job lock
async def test_a_held_job_lock_skips_the_scheduled_run(env: Env) -> None:
    await env.set_epoch(1)
    name, probe = _name(), Probe()
    job = _job(name, probe.body(), every=timedelta(hours=1))
    async with holding(job_lock(env.settings, name, timings=FAST)) as held:  # e.g. a manual run in progress
        assert held.acquired
        run = Leading(_scheduler(env, [job]), FakeLeader(1))
        try:
            await wait_until(lambda: _status_is(env, name, "SKIPPED"), within_s=10)
        finally:
            await run.stop()
    assert probe.calls == 0
    assert "job lock held" in (await env.runs(name))[0]["error"]


async def test_a_manual_run_while_the_job_runs_is_skipped(env: Env) -> None:
    async with holding(job_lock(env.settings, "coupons.release_expired", timings=FAST)) as held:
        assert held.acquired  # stands in for the scheduled run holding it
        outcome = await run_manually(env.settings, env.engine, "coupons.release_expired")
    assert outcome.status is RunStatus.SKIPPED
    after = await run_manually(env.settings, env.engine, "coupons.release_expired")  # lock free again
    assert after.status is RunStatus.SUCCEEDED and after.result == {"released": 0}
