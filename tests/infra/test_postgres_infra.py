"""Real Postgres: migrations round-trip on a scratch database; advisory locks serialize across transactions."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.locks import AdvisoryNamespace, advisory_xact_lock, try_advisory_xact_lock
from tests.infra.conftest import require_postgres

pytestmark = pytest.mark.infra
ROOT = Path(__file__).resolve().parents[2]


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


async def test_alembic_upgrade_downgrade_upgrade_on_scratch_db(live_settings: Settings) -> None:
    require_postgres(live_settings)
    admin_url = (live_settings.MIGRATION_DATABASE_URL or live_settings.DATABASE_URL).get_secret_value()
    scratch = f"food_migtest_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(_dsn(admin_url))
    await admin.execute(f'CREATE DATABASE "{scratch}"')
    scratch_url = admin_url.rsplit("/", 1)[0] + f"/{scratch}"
    env = {**os.environ, "MIGRATION_DATABASE_URL": scratch_url}

    def alembic(*args: str) -> None:
        subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
        )

    async def extensions() -> set[str]:
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            return {r["extname"] for r in await conn.fetch("SELECT extname FROM pg_extension")}
        finally:
            await conn.close()

    try:
        alembic("upgrade", "head")
        assert {"postgis", "pg_trgm", "pg_stat_statements"} <= await extensions()
        alembic("downgrade", "base")
        assert await extensions() == {"plpgsql"}
        alembic("upgrade", "head")
        assert {"postgis", "pg_trgm", "pg_stat_statements"} <= await extensions()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)')
        await admin.close()


@pytest.fixture
async def engine(live_settings: Settings) -> AsyncIterator[AsyncEngine]:
    require_postgres(live_settings)
    eng = create_async_engine(live_settings.DATABASE_URL.get_secret_value())
    yield eng
    await eng.dispose()


async def test_advisory_lock_serializes_two_transactions(engine: AsyncEngine) -> None:
    factory = async_sessionmaker(engine)
    key = f"test:{uuid.uuid4()}"
    order: list[str] = []

    async def holder(session: AsyncSession, started: asyncio.Event) -> None:
        async with session.begin():
            await advisory_xact_lock(session, AdvisoryNamespace.DEMO, key)
            started.set()
            await asyncio.sleep(0.3)
            order.append("holder-commit")

    async def waiter(session: AsyncSession, started: asyncio.Event) -> None:
        await started.wait()
        async with session.begin():
            assert not await try_advisory_xact_lock(session, AdvisoryNamespace.DEMO, key)  # held elsewhere
        async with session.begin():
            await advisory_xact_lock(session, AdvisoryNamespace.DEMO, key)  # blocks until holder commits
            order.append("waiter-acquired")

    started = asyncio.Event()
    async with factory() as s1, factory() as s2:
        await asyncio.gather(holder(s1, started), waiter(s2, started))
    assert order == ["holder-commit", "waiter-acquired"]
