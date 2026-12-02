"""Leader lock rules that need no database: heartbeat headroom vs idle_session_timeout, the derived takeover bounds,
the lock DSN, and refusing a session that does not stay on one backend (transaction-mode pooler)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from app.scheduler.leader import LeaderLock, LeaderTimings, LockSessionError
from tests.conftest import make_settings


def test_heartbeat_must_leave_headroom_before_the_idle_timeout() -> None:
    with pytest.raises(ValidationError, match="SCHEDULER_LOCK_IDLE_TIMEOUT_S must be >= 3 x"):
        make_settings(
            SCHEDULER_HEARTBEAT_INTERVAL_S=3, SCHEDULER_HEARTBEAT_TIMEOUT_S=1, SCHEDULER_LOCK_IDLE_TIMEOUT_S=10
        )
    make_settings(SCHEDULER_HEARTBEAT_INTERVAL_S=2, SCHEDULER_HEARTBEAT_TIMEOUT_S=1, SCHEDULER_LOCK_IDLE_TIMEOUT_S=10)


def test_default_bounds() -> None:
    t = LeaderTimings.from_settings(make_settings())
    assert (t.heartbeat_interval_s, t.heartbeat_timeout_s, t.idle_timeout_s, t.standby_retry_s) == (2.0, 1.0, 10.0, 2.0)
    assert t.crash_takeover_bound_s == 3.0
    assert t.frozen_takeover_bound_s == 13.0


def test_lock_dsn_prefers_the_direct_url() -> None:
    s = make_settings(SCHEDULER_DATABASE_URL="postgresql+asyncpg://u:p@pg-direct:5432/food")
    assert s.scheduler_database_url == "postgresql://u:p@pg-direct:5432/food"
    fallback = make_settings(DATABASE_URL="postgresql+asyncpg://u:p@pgbouncer:6432/food")
    assert fallback.scheduler_database_url == "postgresql://u:p@pgbouncer:6432/food"  # dev/test fallback only


class _PooledConn:
    """What a transaction-mode pooler looks like: the lock is taken on one backend, the next statement lands on
    another one that does not hold it."""

    def __init__(self) -> None:
        self.terminated = False

    async def fetchval(self, query: str, *args: Any) -> Any:
        return "pg_try_advisory_lock" in query

    def is_closed(self) -> bool:
        return False

    def terminate(self) -> None:
        self.terminated = True

    def get_server_pid(self) -> int:
        return 1


async def test_a_session_that_hops_backends_is_refused() -> None:
    conn = _PooledConn()

    async def connect(*_: Any, **kwargs: Any) -> _PooledConn:
        assert kwargs["server_settings"]["application_name"] == "scheduler-lock"
        return conn

    timings = LeaderTimings(heartbeat_interval_s=1, heartbeat_timeout_s=1, idle_timeout_s=6, standby_retry_s=1)
    lock = LeaderLock("postgresql://x", name="t", timings=timings, connect=connect)
    with pytest.raises(LockSessionError, match="no PgBouncer in transaction mode"):
        await lock.try_acquire()
    assert not lock.is_leader and conn.terminated


class _OneAtATimeConn(_PooledConn):
    """Behaves like asyncpg: concurrent operations on one connection are an error (InternalClientError)."""

    def __init__(self) -> None:
        super().__init__()
        self.busy = False
        self.calls = 0

    async def fetchval(self, query: str, *args: Any) -> Any:
        if self.busy:
            raise RuntimeError("cannot switch to state 12; another operation is in progress")
        self.busy = True
        try:
            await asyncio.sleep(0.01)
            self.calls += 1
            return 1 if "scheduler_leader" in query else True
        finally:
            self.busy = False


async def test_heartbeat_and_ensure_never_overlap_on_the_lock_session() -> None:
    conn = _OneAtATimeConn()

    async def connect(*_: Any, **__: Any) -> _OneAtATimeConn:
        return conn

    timings = LeaderTimings(heartbeat_interval_s=1, heartbeat_timeout_s=1, idle_timeout_s=6, standby_retry_s=1)
    lock = LeaderLock("postgresql://x", name="t", timings=timings, connect=connect)
    assert await lock.try_acquire() and lock.epoch == 1
    # the run loop's heartbeat and the scheduler's ensure() fire together (e.g. right after SIGCONT)
    results = await asyncio.gather(*(lock.heartbeat() if i % 2 else lock.ensure() for i in range(20)))
    assert all(results) and lock.step_downs == []


async def test_an_unexpected_error_in_the_lock_check_steps_down_instead_of_crashing() -> None:
    conn = _OneAtATimeConn()

    async def connect(*_: Any, **__: Any) -> _OneAtATimeConn:
        return conn

    timings = LeaderTimings(heartbeat_interval_s=1, heartbeat_timeout_s=1, idle_timeout_s=6, standby_retry_s=1)
    lock = LeaderLock("postgresql://x", name="t", timings=timings, connect=connect)
    assert await lock.try_acquire()

    async def broken(query: str, *args: Any) -> Any:
        raise RuntimeError("an error type nobody listed")

    conn.fetchval = broken  # type: ignore[method-assign]
    assert not await lock.heartbeat()
    assert lock.step_downs == ["connection"] and not lock.is_leader
