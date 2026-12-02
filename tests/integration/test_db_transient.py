"""Transient database errors (Phase 4a): a REAL deadlock is retried by @retry_on_transient_db and both transactions
commit; a lock timeout / statement timeout that is not retried surfaces as 503 + Retry-After (never a 500); retries
that run out raise TransientDatabaseError (503); consumers treat these errors as retryable."""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest
from fastapi import APIRouter, Request
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common.retry import retry_on_transient_db
from app.core.db_errors import TransientDatabaseError, sqlstate_of, transient_reason
from app.core.uow import UnitOfWork
from app.messaging.retry_policy import is_retryable
from tests.conftest import DbApp, DbAppFactory

pytestmark = pytest.mark.db


class Transfer:
    """Locks two rows in a caller-chosen order: two opposite orders at once = a deadlock."""

    def __init__(self, uow: UnitOfWork, first: str, second: str, barrier: asyncio.Barrier) -> None:
        self.uow, self.first, self.second, self.barrier = uow, first, second, barrier
        self.attempts = 0

    @retry_on_transient_db(attempts=3, base_delay_s=0.01)
    async def run(self) -> None:
        self.attempts += 1
        session = self.uow.session
        await session.execute(text("UPDATE demo_accounts SET n = n + 1 WHERE id = :i"), {"i": self.first})
        if self.attempts == 1:
            await self.barrier.wait()  # both hold their first lock: now cross over
        await session.execute(text("UPDATE demo_accounts SET n = n + 1 WHERE id = :i"), {"i": self.second})
        await self.uow.commit()


async def _admin_conn(app: DbApp) -> asyncpg.Connection:
    return await asyncpg.connect(app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))


def _retries(reason: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("db_transient_retries_total", {"reason": reason, "outcome": outcome}) or 0.0


async def test_real_deadlock_is_retried_and_both_transactions_commit(db_app: DbApp) -> None:
    conn = await _admin_conn(db_app)
    await conn.execute("CREATE TABLE IF NOT EXISTS demo_accounts (id text PRIMARY KEY, n int NOT NULL)")
    await conn.execute("INSERT INTO demo_accounts VALUES ('a', 0), ('b', 0) ON CONFLICT (id) DO UPDATE SET n = 0")
    engine = create_async_engine(db_app.db.app_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    barrier = asyncio.Barrier(2)
    before = _retries("deadlock_detected", "retried")
    try:
        async with UnitOfWork(factory) as u1, UnitOfWork(factory) as u2:
            t1, t2 = Transfer(u1, "a", "b", barrier), Transfer(u2, "b", "a", barrier)
            await asyncio.wait_for(asyncio.gather(t1.run(), t2.run()), timeout=30)
        rows = {r["id"]: r["n"] for r in await conn.fetch("SELECT id, n FROM demo_accounts")}
    finally:
        await engine.dispose()
        await conn.execute("DROP TABLE IF EXISTS demo_accounts")
        await conn.close()
    assert rows == {"a": 2, "b": 2}  # both transfers fully applied
    assert sorted((t1.attempts, t2.attempts)) == [1, 2]  # exactly one deadlock victim, re-run once
    assert _retries("deadlock_detected", "retried") == before + 1


@pytest.mark.parametrize(
    ("setup", "statement", "reason"),
    [
        ("SET LOCAL lock_timeout = '50ms'", "SELECT id FROM demo_hot WHERE id = 1 FOR UPDATE", "lock_not_available"),
        ("SET LOCAL statement_timeout = '50ms'", "SELECT pg_sleep(2)", "query_canceled"),
    ],
)
async def test_unretried_transient_error_is_a_503_with_retry_after(
    make_db_app: DbAppFactory, setup: str, statement: str, reason: str
) -> None:
    router = APIRouter()

    @router.get("/test-transient")
    async def transient(request: Request) -> dict[str, Any]:
        async with request.state.container.session_factory() as session, session.begin():
            await session.execute(text(setup))
            await session.execute(text(statement))
        return {}

    app = await make_db_app(admin_router=router)
    conn = await _admin_conn(app)
    await conn.execute("CREATE TABLE IF NOT EXISTS demo_hot (id int PRIMARY KEY)")
    await conn.execute("INSERT INTO demo_hot VALUES (1) ON CONFLICT DO NOTHING")
    holder = conn.transaction()
    await holder.start()
    await conn.execute("SELECT id FROM demo_hot WHERE id = 1 FOR UPDATE")  # someone else holds the row
    before = REGISTRY.get_sample_value("db_transient_errors_total", {"reason": reason}) or 0.0
    try:
        resp = await app.client.get("/api/v1/admin/test-transient")
    finally:
        await holder.rollback()
        await conn.execute("DROP TABLE IF EXISTS demo_hot")
        await conn.close()
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "1"
    assert resp.json()["errors"][0]["code"] == "SERVICE_UNAVAILABLE"
    assert (REGISTRY.get_sample_value("db_transient_errors_total", {"reason": reason}) or 0.0) == before + 1


class _FakeOrigError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _dbapi(sqlstate: str) -> DBAPIError:
    return DBAPIError("SELECT 1", None, _FakeOrigError(sqlstate))


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("40P01", "deadlock_detected"),
        ("40001", "serialization_failure"),
        ("55P03", "lock_not_available"),
        ("57014", "query_canceled"),
        ("23505", None),
    ],
)
def test_classification(state: str, reason: str | None) -> None:
    exc = _dbapi(state)
    assert sqlstate_of(exc) == state and transient_reason(exc) == reason
    assert is_retryable(exc)  # consumers retry every DB error through the tiers (not only transient ones)


async def test_retries_running_out_raise_a_503_error() -> None:
    class Service:
        def __init__(self) -> None:
            self.calls = 0

            class _Uow:
                async def rollback(self) -> None:
                    return None

            self.uow = _Uow()

        @retry_on_transient_db(attempts=3, base_delay_s=0.001)
        async def run(self) -> None:
            self.calls += 1
            raise _dbapi("40P01")

    service = Service()
    with pytest.raises(TransientDatabaseError) as err:
        await service.run()
    assert service.calls == 3 and err.value.http_status == 503 and err.value.headers == {"Retry-After": "1"}
