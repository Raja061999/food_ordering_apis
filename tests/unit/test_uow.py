"""Unit of Work: explicit commit, rollback by default, repository registry, events never silently dropped."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.common.base.repository import BaseRepository
from app.core.uow import UnitOfWork
from tests.unit.test_base_repository import Widget, WidgetRepository


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Widget.__table__.create)  # type: ignore[attr-defined]
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as s:
        return int((await s.execute(text("SELECT count(*) FROM test_widgets"))).scalar_one())


async def test_commit_persists(factory: async_sessionmaker[AsyncSession]) -> None:
    async with UnitOfWork(factory) as uow:
        await uow.repo(WidgetRepository).add(Widget(name="kept"))
        await uow.commit()
    assert await _count(factory) == 1


async def test_no_commit_means_rollback(factory: async_sessionmaker[AsyncSession]) -> None:
    async with UnitOfWork(factory) as uow:
        await uow.repo(WidgetRepository).add(Widget(name="discarded"))
    assert await _count(factory) == 0


async def test_exception_rolls_back(factory: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(RuntimeError):
        async with UnitOfWork(factory) as uow:
            await uow.repo(WidgetRepository).add(Widget(name="boom"))
            raise RuntimeError("business rule failed")
    assert await _count(factory) == 0


async def test_repo_is_cached_per_uow(factory: async_sessionmaker[AsyncSession]) -> None:
    async with UnitOfWork(factory) as uow:
        repo: BaseRepository[Widget] = uow.repo(WidgetRepository)
        assert uow.repo(WidgetRepository) is repo
        assert repo.session is uow.session


async def test_events_written_in_same_transaction_or_refused(factory: async_sessionmaker[AsyncSession]) -> None:
    async with UnitOfWork(factory) as uow:  # default writer = the outbox table; unknown event types are refused
        uow.add_event({"type": "WidgetCreated"})
        with pytest.raises(TypeError, match="unsupported event type"):
            await uow.commit()

    written: list[Any] = []

    async def writer(session: AsyncSession, events: list[Any]) -> None:
        assert session.in_transaction()  # same transaction as the business change
        written.extend(events)

    async with UnitOfWork(factory, outbox_writer=writer) as uow:
        await uow.repo(WidgetRepository).add(Widget(name="with-event"))
        uow.add_event({"type": "WidgetCreated"})
        await uow.commit()
        assert uow.pending_events == ()
    assert written == [{"type": "WidgetCreated"}]
    assert await _count(factory) == 1
