"""Phase 4b Part 0: scheduler leader election on a REAL Postgres, with REAL processes.
- the lock session is dedicated (own connection, application_name='scheduler-lock', idle_session_timeout set);
- kill -9 of the leader: a standby takes over within the crash bound;
- SIGSTOP (frozen leader, its TCP connection still open): Postgres ends the idle lock session, a standby takes over
  within the frozen bound; after SIGCONT the old leader steps down and starts NOTHING;
- the same freeze with the REAL Scheduler: the standby scheduler runs the job under a new epoch, the zombie's
  epoch writes no run row and no job effect after the freeze, and its in-flight RUNNING row (if any) is ABANDONED;
- a hung heartbeat (network black hole, via a stalling TCP proxy): the leader steps down within interval + timeout,
  cancels its running job (the server-side query is cancelled too), and a standby takes over once Postgres ends the
  stalled session.
No fixed sleeps: every wait polls a condition with a bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from urllib.parse import urlparse

import asyncpg
import pytest
from prometheus_client import REGISTRY

from app.scheduler.leader import LOCK_APPLICATION_NAME, LeaderLock, LeaderTimings
from tests.conftest import ScratchDb
from tests.integration.kafka_support import ROOT, wait_until

pytestmark = pytest.mark.db

# Compressed timings (validated like Settings: 3 x (H + B) <= T)
FAST = LeaderTimings(heartbeat_interval_s=0.2, heartbeat_timeout_s=0.3, idle_timeout_s=1.5, standby_retry_s=0.2)
SLACK_S = 1.0  # scheduling + process start noise on a loaded CI box


def _report(message: str) -> None:
    print(f"\n  {message}")  # noqa: T201 - the measured bound is the evidence (run with -s)


def _plain(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


@dataclass
class Db:
    dsn: str
    admin: asyncpg.Connection

    async def lock_holder(self, lock: LeaderLock) -> int | None:
        """Backend pid currently holding `lock`'s advisory lock (None = free)."""
        ns, key = lock.key
        value = await self.admin.fetchval(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 2"
            " AND classid::int8 = ($1::int8 & 4294967295) AND objid::int8 = ($2::int8 & 4294967295)",
            ns,
            key,
        )
        return int(value) if value is not None else None

    async def ticks_after(self, worker: str, wall: float) -> int:
        return int(
            await self.admin.fetchval(
                "SELECT count(*) FROM leader_ticks WHERE worker = $1 AND started_at > to_timestamp($2)", worker, wall
            )
        )


@pytest.fixture
async def db(scratch_db: ScratchDb) -> AsyncIterator[Db]:
    admin = await asyncpg.connect(_plain(scratch_db.admin_url))
    await admin.execute(
        "CREATE TABLE IF NOT EXISTS leader_ticks (worker text NOT NULL, started_at timestamptz NOT NULL)"
    )
    await admin.execute("TRUNCATE leader_ticks")
    try:
        yield Db(dsn=_plain(scratch_db.app_url), admin=admin)
    finally:
        await admin.close()


def _name() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"  # a private lock key per test


@dataclass
class Worker:
    """A leader_worker subprocess; `events` collects its @@ lines."""

    proc: asyncio.subprocess.Process
    events: list[tuple[float, str, str]] = field(default_factory=list)
    reader: asyncio.Task[None] | None = None

    def has(self, event: str) -> bool:
        return any(e == event for _, e, _ in self.events)

    def value(self, event: str) -> str:
        return next(v for _, e, v in self.events if e == event)

    async def kill(self) -> None:
        if self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.send_signal(signal.SIGCONT)
                self.proc.kill()
            await self.proc.wait()
        if self.reader is not None:
            self.reader.cancel()


async def _spawn(db: Db, name: str, label: str, t: LeaderTimings = FAST, mode: str = "tick") -> Worker:
    args = [str(x) for x in (t.idle_timeout_s, t.heartbeat_interval_s, t.heartbeat_timeout_s, t.standby_retry_s)]
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tests.integration.leader_worker", db.dsn, name, label, *args, mode,
        cwd=ROOT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    worker = Worker(proc)

    async def read() -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode().strip()
            if line.startswith("@@"):
                event, _, value = line[2:].partition(" ")
                worker.events.append((time.monotonic(), event, value))

    worker.reader = asyncio.create_task(read())
    return worker


class Standby:
    """An in-process LeaderLock campaigning in the background; `elected_at` = monotonic time it became leader."""

    def __init__(self, db: Db, name: str, t: LeaderTimings = FAST) -> None:
        self.lock = LeaderLock(db.dsn, name=name, timings=t)
        self.stop = asyncio.Event()
        self.elected_at: float | None = None
        self.task: asyncio.Task[None] | None = None

    async def _lead(self, _: LeaderLock) -> None:
        self.elected_at = time.monotonic()
        await asyncio.Event().wait()

    def start(self) -> None:
        self.task = asyncio.create_task(self.lock.run(self.stop, self._lead))

    async def close(self) -> None:
        self.stop.set()
        if self.task is not None:
            await asyncio.wait_for(self.task, timeout=5)


async def _running(predicate: object, within_s: float) -> float:
    async def check() -> bool:
        return bool(predicate() if callable(predicate) else predicate)

    return await wait_until(check, within_s=within_s)


# ---------------------------------------------------------------------------------------------- dedicated session
async def test_lock_session_is_dedicated_named_and_bounded(db: Db) -> None:
    name = _name()
    a, b = LeaderLock(db.dsn, name=name, timings=FAST), LeaderLock(db.dsn, name=name, timings=FAST)
    try:
        assert await a.try_acquire()
        row = await db.admin.fetchrow(
            "SELECT application_name, backend_type FROM pg_stat_activity WHERE pid = $1", a.backend_pid
        )
        assert row is not None and row["application_name"] == LOCK_APPLICATION_NAME
        assert row["backend_type"] == "client backend"
        assert await db.lock_holder(a) == a.backend_pid
        conn = a._conn  # the lock session itself
        assert conn is not None
        assert await conn.fetchval("SHOW idle_session_timeout") == "1500ms"
        assert await conn.fetchval("SHOW statement_timeout") == "300ms"
        assert not await b.try_acquire()  # one leader
        assert await a.heartbeat()
        await a.release()
        assert await db.lock_holder(a) is None
        assert await b.try_acquire()
    finally:
        await a.release()
        await b.release()


# ---------------------------------------------------------------------------------------------- kill -9
async def test_kill_9_leader_standby_takes_over_within_the_crash_bound(db: Db) -> None:
    name = _name()
    worker = await _spawn(db, name, "A")
    standby = Standby(db, name)
    try:
        await _running(lambda: worker.has("LEADER"), within_s=15)
        standby.start()
        await wait_until(lambda: _ticked(db, "A"), within_s=5)
        killed_at = time.monotonic()
        worker.proc.send_signal(signal.SIGKILL)
        await _running(lambda: standby.elected_at is not None, within_s=FAST.crash_takeover_bound_s + SLACK_S)
        assert standby.elected_at is not None
        takeover = standby.elected_at - killed_at
        _report(f"kill -9 takeover: {takeover:.3f} s (bound {FAST.crash_takeover_bound_s:.1f} s)")
        assert takeover <= FAST.crash_takeover_bound_s + SLACK_S
        assert await db.lock_holder(standby.lock) == standby.lock.backend_pid
    finally:
        await worker.kill()
        await standby.close()


async def _ticked(db: Db, worker: str) -> bool:
    return await db.ticks_after(worker, 0) > 0


# ---------------------------------------------------------------------------------------------- SIGSTOP (zombie)
async def test_frozen_leader_loses_the_lock_and_runs_nothing_after_resume(db: Db) -> None:
    name = _name()
    worker = await _spawn(db, name, "A")
    standby = Standby(db, name)
    try:
        await _running(lambda: worker.has("LEADER"), within_s=15)
        old_backend = int(worker.value("LEADER"))
        standby.start()
        await wait_until(lambda: _ticked(db, "A"), within_s=5)

        frozen_wall, frozen_at = time.time(), time.monotonic()
        worker.proc.send_signal(signal.SIGSTOP)  # its TCP connection stays open: only idle_session_timeout frees it
        await _running(lambda: standby.elected_at is not None, within_s=FAST.frozen_takeover_bound_s + SLACK_S)
        assert standby.elected_at is not None
        takeover = standby.elected_at - frozen_at
        _report(
            f"SIGSTOP takeover: {takeover:.3f} s (T {FAST.idle_timeout_s} s, bound {FAST.frozen_takeover_bound_s} s)"
        )
        assert FAST.idle_timeout_s - 0.3 <= takeover <= FAST.frozen_takeover_bound_s + SLACK_S  # freed by the timeout
        gone = await db.admin.fetchval("SELECT count(*) FROM pg_stat_activity WHERE pid = $1", old_backend)
        assert gone == 0  # Postgres ended the frozen leader's lock session

        worker.proc.send_signal(signal.SIGCONT)
        await _running(lambda: worker.has("STEPPED_DOWN"), within_s=5)
        _report(f"resumed old leader stepped down: reason={worker.value('STEPPED_DOWN')}")
        # nothing STARTED by the old leader after it was frozen, and it did not take the lock back
        assert await db.ticks_after("A", frozen_wall) == 0
        assert await db.lock_holder(standby.lock) == standby.lock.backend_pid
        assert sum(1 for _, e, _ in worker.events if e == "LEADER") == 1
    finally:
        await worker.kill()
        await standby.close()


# ---------------------------------------------------------------------------------------------- hung heartbeat
class StallProxy:
    """TCP proxy that can black-hole a link (no bytes, no FIN either way): a network partition on demand."""

    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.flowing = asyncio.Event()
        self.flowing.set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(65536):
                await self.flowing.wait()
                writer.write(data)
                await writer.drain()
        await self.flowing.wait()  # a black-holed link does not deliver the FIN either
        writer.close()

    async def _handle(self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        up_r, up_w = await asyncio.open_connection(self.host, self.port)
        self._writers += [client_w, up_w]
        for t in (self._pipe(client_r, up_w), self._pipe(up_r, client_w)):
            task = asyncio.create_task(t)
            self._tasks.add(task)

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        for w in self._writers:
            w.close()
        if self._server is not None:
            self._server.close()


async def test_hung_heartbeat_steps_down_at_once_and_cancels_the_running_job(db: Db) -> None:
    name = _name()
    parsed = urlparse(db.dsn)
    proxy = StallProxy(parsed.hostname or "localhost", parsed.port or 5432)
    port = await proxy.start()
    via_proxy = db.dsn.replace(f"@{parsed.hostname}:{parsed.port}", f"@127.0.0.1:{port}")
    leader = LeaderLock(via_proxy, name=name, timings=FAST)
    job_conn = await asyncpg.connect(db.dsn)
    job_pid = job_conn.get_server_pid()
    job_cancelled = asyncio.Event()
    job_running = asyncio.Event()

    async def lead(_: LeaderLock) -> None:
        job_running.set()
        try:
            await job_conn.execute("SELECT pg_sleep(60)")  # a long server-side statement
        except asyncio.CancelledError:
            job_cancelled.set()
            raise

    before = REGISTRY.get_sample_value("scheduler_heartbeat_failures_total", {"lock": name, "reason": "timeout"}) or 0
    stop = asyncio.Event()
    run = asyncio.create_task(leader.run(stop, lead))
    standby = Standby(db, name)
    try:
        await _running(job_running.is_set, within_s=5)
        await wait_until(lambda: _active_sleep(db, job_pid), within_s=5)
        standby.start()
        stalled_at = time.monotonic()
        proxy.flowing.clear()

        beat = FAST.heartbeat_interval_s + FAST.heartbeat_timeout_s
        await _running(lambda: not leader.is_leader, within_s=beat + SLACK_S)
        step_down = time.monotonic() - stalled_at
        _report(f"hung heartbeat -> step down in {step_down:.3f} s (H + B = {beat:.1f} s)")
        assert step_down <= beat + SLACK_S
        assert leader.step_downs == ["timeout"]
        await _running(job_cancelled.is_set, within_s=FAST.heartbeat_timeout_s + SLACK_S)
        # asyncio cancellation alone would leave pg_sleep running; asyncpg sends a server-side cancel
        await wait_until(lambda: _no_active_sleep(db, job_pid), within_s=5)
        after = REGISTRY.get_sample_value("scheduler_heartbeat_failures_total", {"lock": name, "reason": "timeout"})
        assert after == before + 1

        # Postgres still sees the stalled lock session as idle, then ends it: the standby takes over
        await _running(lambda: standby.elected_at is not None, within_s=FAST.frozen_takeover_bound_s + SLACK_S)
        assert standby.elected_at is not None
        _report(f"standby took over {standby.elected_at - stalled_at:.3f} s after the stall")
        assert standby.elected_at - stalled_at >= FAST.idle_timeout_s - 0.3
    finally:
        stop.set()
        proxy.flowing.set()
        await asyncio.wait_for(run, timeout=5)
        await standby.close()
        await proxy.close()
        await job_conn.close(timeout=2)


async def _active_sleep(db: Db, pid: int) -> bool:
    return bool(
        await db.admin.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE pid = $1 AND state = 'active' AND query LIKE '%pg_sleep%'", pid
        )
    )


async def _no_active_sleep(db: Db, pid: int) -> bool:
    return not await _active_sleep(db, pid)


# ---------------------------------------------------------------------------------------------- SIGSTOP + Scheduler
async def test_frozen_scheduler_leader_runs_nothing_after_resume_and_the_standby_takes_over(db: Db) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: PLC0415

    from app.scheduler.runtime import build_scheduler  # noqa: PLC0415
    from tests.conftest import make_settings  # noqa: PLC0415
    from tests.integration.leader_worker import tick_job  # noqa: PLC0415

    name = _name()
    await db.admin.execute("TRUNCATE scheduler_runs, scheduler_leader")
    worker = await _spawn(db, name, "A", mode="scheduler")
    settings = make_settings(
        DATABASE_URL=db.dsn.replace("postgresql://", "postgresql+asyncpg://", 1),
        SCHEDULER_HEARTBEAT_INTERVAL_S=FAST.heartbeat_interval_s,
        SCHEDULER_HEARTBEAT_TIMEOUT_S=FAST.heartbeat_timeout_s,
        SCHEDULER_LOCK_IDLE_TIMEOUT_S=FAST.idle_timeout_s,
        SCHEDULER_STANDBY_RETRY_S=FAST.standby_retry_s,
        SCHEDULER_TICK_S=0.05,
    )
    engine = create_async_engine(settings.DATABASE_URL.get_secret_value())
    standby, scheduler = build_scheduler(
        settings, engine, async_sessionmaker(engine), storage=None, jobs=[tick_job("B")], lock_name=name
    )
    stop = asyncio.Event()
    campaign: asyncio.Task[None] | None = None
    try:
        await _running(lambda: worker.has("LEADER"), within_s=15)
        campaign = asyncio.create_task(standby.run(stop, scheduler.lead))  # standby only once A leads
        old_epoch = int(worker.value("LEADER").split()[1])
        await wait_until(lambda: _ticked(db, "A"), within_s=10)

        frozen_wall, frozen_at = time.time(), time.monotonic()
        worker.proc.send_signal(signal.SIGSTOP)
        await _running(lambda: standby.is_leader, within_s=FAST.frozen_takeover_bound_s + SLACK_S)
        _report(
            f"scheduler SIGSTOP takeover: {time.monotonic() - frozen_at:.3f} s, epoch {old_epoch} -> {standby.epoch}"
        )
        assert standby.epoch == old_epoch + 1
        await wait_until(lambda: _ticked(db, "B"), within_s=10)  # the standby's scheduler runs the job

        worker.proc.send_signal(signal.SIGCONT)
        resumed_wall = time.time()
        await _running(lambda: worker.has("STEPPED_DOWN"), within_s=5)
        await wait_until(lambda: _ticks_after(db, "B", resumed_wall), within_s=10)  # B still runs after A resumed
        assert await db.ticks_after("A", frozen_wall) == 0  # no job effect by the zombie after the freeze
        late = await db.admin.fetchval(
            "SELECT count(*) FROM scheduler_runs WHERE epoch = $1 AND started_at > to_timestamp($2)",
            old_epoch,
            frozen_wall,
        )
        assert late == 0  # and no run row started under its epoch after the freeze
        running = await db.admin.fetchval(
            "SELECT count(*) FROM scheduler_runs WHERE epoch = $1 AND status = 'RUNNING'", old_epoch
        )
        assert running == 0  # anything it left RUNNING was ABANDONED by the new leader
        assert await db.lock_holder(standby) == standby.backend_pid
    finally:
        await worker.kill()
        stop.set()
        if campaign is not None:
            await asyncio.wait_for(campaign, timeout=10)
        await engine.dispose()


async def _ticks_after(db: Db, worker: str, wall: float) -> bool:
    return await db.ticks_after(worker, wall) > 0
