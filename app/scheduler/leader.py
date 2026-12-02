"""
PURPOSE:    Leader election for the scheduler: a SESSION-level Postgres advisory lock held on ONE dedicated connection,
            kept alive and re-verified by a heartbeat; losing it cancels everything the leader was running.
LAYER:      scheduler (infrastructure)
DEPENDS ON: asyncpg (directly, NOT the SQLAlchemy pool), core.config, core.locks (namespace + key), core.metrics
USED BY:    workers.scheduler, tests/integration/test_scheduler_leader.py, tests/integration/leader_worker.py

Failure modes and their bounds (ADR 0016; R = standby retry, T = idle_session_timeout, H = heartbeat interval,
B = heartbeat timeout):
    leader crashes / kill -9 / clean exit -> the OS closes the socket, Postgres frees the lock at once;
                                             a standby takes over within R (+ one connect).
    leader FROZEN (SIGSTOP, VM pause, GC)  -> its TCP connection stays open, so the lock would be held forever.
    or network black hole                    idle_session_timeout = T on the lock session makes Postgres end the
                                             session T after the last heartbeat; takeover within T + R.
                                             On resume the zombie's next heartbeat fails -> it steps down.
    heartbeat slow / hung                  -> asyncio.wait_for(B) on the client: step down AT ONCE, cancel the jobs,
                                             drop the connection (Postgres frees the lock now or within T).
    transaction-mode pooler in the DSN     -> the lock is not visible on the backend that answers the next statement;
                                             acquisition refuses with LockSessionError (and every heartbeat checks it).

NOT a fence on its own: a zombie may still be inside a job when it wakes. Runs are fenced by
scheduler_runs UNIQUE (job_name, scheduled_for) + the lock epoch (Part 1), and jobs are idempotent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

import asyncpg

from app.core.config import Settings
from app.core.locks import AdvisoryNamespace, advisory_key
from app.core.logging import get_logger
from app.core.metrics import SCHEDULER_HEARTBEAT_FAILURES, SCHEDULER_IS_LEADER, SCHEDULER_LOCK_EPOCH

log = get_logger()

LOCK_APPLICATION_NAME = "scheduler-lock"

# Is the two-int advisory lock ($1, $2) held by THIS backend? pg_locks shows the keys as unsigned oids
# (classid = key1, objid = key2, objsubid = 2 for the two-int form), hence the & 0xFFFFFFFF.
_HOLDS = """
SELECT EXISTS (
    SELECT 1 FROM pg_locks
     WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid() AND objsubid = 2
       AND classid::int8 = ($1::int8 & 4294967295) AND objid::int8 = ($2::int8 & 4294967295)
)
"""

# Fencing token: incremented ON THE LOCK SESSION right after acquiring, i.e. while the lock is provably held. Every run
# stores it; a run starts / records its outcome only while scheduler_leader still shows it (ADR 0016 section 4).
_BUMP_EPOCH = """
INSERT INTO scheduler_leader (name, epoch, holder, acquired_at) VALUES ($1, 1, $2, clock_timestamp())
ON CONFLICT (name) DO UPDATE
   SET epoch = scheduler_leader.epoch + 1, holder = EXCLUDED.holder, acquired_at = EXCLUDED.acquired_at
RETURNING epoch
"""

Connect = Callable[..., Awaitable[asyncpg.Connection]]
Lead = Callable[["LeaderLock"], Coroutine[Any, Any, None]]


class LockSessionError(RuntimeError):
    """The lock session does not stay on one backend (a transaction-mode pooler in SCHEDULER_DATABASE_URL)."""


class LockLostError(RuntimeError):
    """A held job lock failed its heartbeat while the job ran; the job was cancelled (see `holding`)."""


def default_holder() -> str:
    """`host:pid`, stored with the epoch and every run (who ran it)."""
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True, slots=True)
class LeaderTimings:
    """Heartbeat / idle / retry timings and the takeover bounds they imply (validated in Settings)."""

    heartbeat_interval_s: float
    heartbeat_timeout_s: float
    idle_timeout_s: float
    standby_retry_s: float

    @classmethod
    def from_settings(cls, settings: Settings) -> LeaderTimings:
        return cls(
            heartbeat_interval_s=settings.SCHEDULER_HEARTBEAT_INTERVAL_S,
            heartbeat_timeout_s=settings.SCHEDULER_HEARTBEAT_TIMEOUT_S,
            idle_timeout_s=settings.SCHEDULER_LOCK_IDLE_TIMEOUT_S,
            standby_retry_s=settings.SCHEDULER_STANDBY_RETRY_S,
        )

    @property
    def crash_takeover_bound_s(self) -> float:
        """Leader process died: the next standby attempt (+ connect, capped like a heartbeat)."""
        return self.standby_retry_s + self.heartbeat_timeout_s

    @property
    def frozen_takeover_bound_s(self) -> float:
        """Leader frozen or cut off: Postgres ends its idle session after T, then the next standby attempt."""
        return self.idle_timeout_s + self.standby_retry_s + self.heartbeat_timeout_s


class LeaderLock:
    """
    PATTERN:      Leader election (a lease on a session advisory lock) + heartbeat; `run()` is the elect / lead /
                  step-down loop.
    WHY:          Several scheduler replicas for availability, but each job must have ONE runner. Postgres is already
                  the system of record: its session locks die with the session (no TTL to tune, unlike a Redis
                  lease), and `idle_session_timeout` turns a frozen holder into a bounded outage instead of a forever
                  one. The heartbeat both keeps the session non-idle AND re-verifies that the lock is still ours.
    HOW TO EXTEND: another singleton role = another `name` (its own key in the SCHEDULER_LEADER namespace). Call
                  `ensure()` right before starting any unit of work; never cache "I am the leader". A per-job
                  mutex is the same class in the SCHEDULER_JOB namespace without an epoch (`job_lock`), held with
                  `holding()`.
    USED BY:      workers.scheduler, app.scheduler.scheduler (leader), app.scheduler.job_lock (per-job locks);
                  the leader / takeover tests.

    SAFETY:
      - ONE dedicated asyncpg connection, outside the SQLAlchemy pool, with application_name='scheduler-lock'
        (visible in pg_stat_activity), statement_timeout = heartbeat timeout and idle_session_timeout = T.
      - Jobs run on OTHER connections (the pool), inside the `lead` task: stepping down cancels that task.
    """

    def __init__(
        self,
        dsn: str,
        *,
        name: str = "scheduler",
        timings: LeaderTimings,
        namespace: AdvisoryNamespace = AdvisoryNamespace.SCHEDULER_LEADER,
        track_epoch: bool = True,
        holder: str | None = None,
        connect: Connect = asyncpg.connect,
    ) -> None:
        self.dsn = dsn
        self.name = name
        self.timings = timings
        self.key = (int(namespace), advisory_key(name))
        # Only the leader role bumps an epoch and reports the leader metrics (a job lock must not count as a leader).
        self.track_epoch = track_epoch
        self.holder = holder or default_holder()
        self._connect = connect
        self._conn: asyncpg.Connection | None = None
        # SAFETY: ONE operation at a time on the lock session. The run loop's heartbeat and an ensure() inside `lead`
        # can coincide (always, right after a SIGSTOP/SIGCONT); asyncpg rejects concurrent use with
        # InternalClientError, which once crashed a resumed leader (found by the 20x run).
        self._io = asyncio.Lock()
        self.is_leader = False
        self.epoch: int | None = None
        self.backend_pid: int | None = None
        self.elected_at: float | None = None  # monotonic
        self.step_downs: list[str] = []  # reasons, for logs and tests
        if track_epoch:  # a standby exports 0 from the start (the no-leader alert sums every replica)
            SCHEDULER_IS_LEADER.labels(lock=name).set(0)

    @classmethod
    def from_settings(cls, settings: Settings, *, name: str = "scheduler") -> LeaderLock:
        return cls(settings.scheduler_database_url, name=name, timings=LeaderTimings.from_settings(settings))

    # ------------------------------------------------------------------ session
    async def _open(self) -> asyncpg.Connection:
        t = self.timings
        return await self._connect(
            self.dsn,
            timeout=t.heartbeat_timeout_s,
            server_settings={
                "application_name": LOCK_APPLICATION_NAME,
                # SAFETY: a frozen holder loses the lock T after its last statement (keeps the outage bounded)
                "idle_session_timeout": str(int(t.idle_timeout_s * 1000)),
                # the server also gives up on a heartbeat the client already abandoned
                "statement_timeout": str(int(t.heartbeat_timeout_s * 1000)),
            },
        )

    def _drop_connection(self) -> None:
        # terminate(), not close(): close() waits for the server, which is exactly what may be unreachable now.
        if self._conn is not None:
            self._conn.terminate()
        self._conn = None

    async def _call(self, query: str, *args: Any) -> Any:
        """One statement on the lock session, serialized; waiting for the session counts against the B timeout."""

        async def serialized() -> Any:
            async with self._io:
                if self._conn is None or self._conn.is_closed():
                    raise asyncpg.ConnectionDoesNotExistError("lock session gone")
                return await self._conn.fetchval(query, *args)

        return await asyncio.wait_for(serialized(), timeout=self.timings.heartbeat_timeout_s)

    # ------------------------------------------------------------------ acquire / verify / release
    async def try_acquire(self) -> bool:
        """
        One non-blocking attempt (pg_try_advisory_lock). True = we are the leader now.

        Raises:
            LockSessionError: the lock is not visible on the backend answering the next statement (pooler).
        """
        if self.is_leader:
            return True
        try:
            if self._conn is None or self._conn.is_closed():
                self._conn = await self._open()
            got = bool(await self._call("SELECT pg_try_advisory_lock($1::int, $2::int)", *self.key))
        except Exception as exc:  # noqa: BLE001 - any failure: no leadership this round, retry later
            log.warning("scheduler.lock.attempt_failed", lock=self.name, error=type(exc).__name__)
            self._drop_connection()
            return False
        if not got:
            return False
        # SAFETY: a session lock only means something if the session stays on ONE backend.
        try:
            pinned = bool(await self._call(_HOLDS, *self.key))
            epoch = int(await self._call(_BUMP_EPOCH, self.name, self.holder)) if pinned and self.track_epoch else None
        except Exception as exc:  # noqa: BLE001 - never lead without a verified pin and an epoch
            log.warning("scheduler.lock.epoch_failed", lock=self.name, error=type(exc).__name__)
            self._drop_connection()  # frees the lock: never lead without an epoch
            return False
        if not pinned:
            self._drop_connection()
            raise LockSessionError(
                "advisory lock not visible on the next statement's backend: SCHEDULER_DATABASE_URL must be a direct "
                "Postgres DSN (no PgBouncer in transaction mode)"
            )
        self.is_leader = True
        self.epoch = epoch
        self.backend_pid = self._conn.get_server_pid()
        self.elected_at = time.monotonic()
        if self.track_epoch:
            SCHEDULER_IS_LEADER.labels(lock=self.name).set(1)
            SCHEDULER_LOCK_EPOCH.labels(lock=self.name).set(epoch or 0)
        log.info("scheduler.lock.acquired", lock=self.name, backend_pid=self.backend_pid, epoch=epoch)
        return True

    async def heartbeat(self) -> bool:
        """
        Re-verify the lock on its own session (and so keep the session non-idle). Any failure = step down at once.

        Returns:
            True if we are still the leader.
        """
        if not self.is_leader:
            return False
        reason: str | None = None
        try:
            if not await self._call(_HOLDS, *self.key):
                reason = "lost"
        except TimeoutError:
            reason = "timeout"
        except Exception:  # noqa: BLE001 - ANY failure of the lock check = step down (never crash the leader)
            reason = "connection"
        if reason is not None:
            self._step_down(reason)
            return False
        return True

    async def ensure(self) -> bool:
        """Call RIGHT BEFORE starting a unit of work: a live check, never a cached flag."""
        return await self.heartbeat()

    def _step_down(self, reason: str) -> None:
        self.is_leader = False
        self.step_downs.append(reason)
        if self.track_epoch:
            SCHEDULER_IS_LEADER.labels(lock=self.name).set(0)
            SCHEDULER_HEARTBEAT_FAILURES.labels(lock=self.name, reason=reason).inc()
        log.warning("scheduler.lock.stepped_down", lock=self.name, reason=reason, backend_pid=self.backend_pid)
        self._drop_connection()

    async def release(self) -> None:
        """Clean shutdown: unlock and close (best effort; a dead session frees the lock anyway)."""
        if self.is_leader and self._conn is not None:
            with contextlib.suppress(Exception):
                await self._call("SELECT pg_advisory_unlock($1::int, $2::int)", *self.key)
            self.is_leader = False
            if self.track_epoch:
                SCHEDULER_IS_LEADER.labels(lock=self.name).set(0)
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._conn.close(), timeout=self.timings.heartbeat_timeout_s)
        self._drop_connection()

    # ------------------------------------------------------------------ elect / lead / step down
    async def run(self, stop: asyncio.Event, lead: Lead) -> None:
        """
        Until `stop`: standby (retry every R) -> leader (run `lead(self)` as a task, heartbeat every H) -> on a
        failed heartbeat cancel `lead` and go back to standby. `lead` must run all jobs as its own child tasks.
        """
        task: asyncio.Task[None] | None = None
        try:
            while not stop.is_set():
                if not self.is_leader:
                    if await self.try_acquire():
                        task = asyncio.create_task(lead(self), name=f"lead:{self.name}")
                        continue
                    await _sleep_or_stop(stop, self.timings.standby_retry_s)
                    continue
                await _sleep_or_stop(stop, self.timings.heartbeat_interval_s, task)
                if stop.is_set():
                    break
                if not self.is_leader:  # an ensure() inside `lead` already stepped down
                    await _cancel(task, self.timings.heartbeat_timeout_s)
                    task = None
                    continue
                if task is not None and task.done():
                    # `lead` ended on its own (a bug, or it raised): give the lock up so a healthy replica can lead.
                    exc = None if task.cancelled() else task.exception()
                    log.error("scheduler.lead.exited", lock=self.name, error=type(exc).__name__ if exc else None)
                    task = None
                    await self.release()
                    await _sleep_or_stop(stop, self.timings.standby_retry_s)
                    continue
                if not await self.heartbeat():
                    await _cancel(task, self.timings.heartbeat_timeout_s)
                    task = None
        finally:
            await _cancel(task, self.timings.heartbeat_timeout_s)
            await self.release()


async def _sleep_or_stop(stop: asyncio.Event, seconds: float, task: asyncio.Task[None] | None = None) -> None:
    """Sleep up to `seconds`, waking early on stop (or when `task` finishes)."""
    waiters: set[asyncio.Future[Any]] = {asyncio.ensure_future(stop.wait())}
    if task is not None:
        waiters.add(task)
    _, pending = await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    for fut in pending:
        if fut is not task:
            fut.cancel()


async def _cancel(task: asyncio.Task[None] | None, grace_s: float) -> None:
    """Cancel the lead task (and so its jobs); wait a bounded grace for it to unwind."""
    if task is None or task.done():
        return
    task.cancel()
    _, pending = await asyncio.wait({task}, timeout=grace_s)
    if pending:
        log.error("scheduler.lead.cancel_slow", grace_s=grace_s)


@dataclass(slots=True)
class Held:
    """What `holding()` yields: whether the lock was taken, and whether it was lost while held."""

    acquired: bool
    lost: bool = False


@contextlib.asynccontextmanager
async def holding(lock: LeaderLock) -> AsyncIterator[Held]:
    """
    Hold `lock` for the body of the `async with`, heartbeating every H. Not acquired -> yields Held(False) and the
    body decides (skip). Heartbeat failure while held -> the body's task is cancelled and LockLostError raised.
    """
    if not await lock.try_acquire():
        yield Held(acquired=False)
        return
    held = Held(acquired=True)
    owner = asyncio.current_task()
    assert owner is not None  # noqa: S101 - always inside a task

    async def beat() -> None:
        while True:
            await asyncio.sleep(lock.timings.heartbeat_interval_s)
            if not await lock.heartbeat():
                held.lost = True
                owner.cancel()
                return

    beater = asyncio.create_task(beat(), name=f"lock-heartbeat:{lock.name}")
    try:
        yield held
    except asyncio.CancelledError:
        if held.lost:
            owner.uncancel()
            raise LockLostError(f"lock {lock.name} lost while held") from None
        raise
    finally:
        beater.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beater
        await lock.release()
