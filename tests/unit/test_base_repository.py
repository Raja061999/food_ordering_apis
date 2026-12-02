"""BaseRepository + mixins on SQLite: soft-delete filtering, keyset paging, page cap, optimistic locking."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.exc import StaleDataError

from app.common.base.models import (
    AuditMixin,
    Base,
    OptimisticLockMixin,
    SoftDeleteMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.common.base.repository import MAX_PAGE_SIZE, BaseRepository
from app.core.exceptions import NotFoundError


class Widget(UUIDPrimaryKeyMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, OptimisticLockMixin, Base):
    """Test-only model exercising every mixin."""

    __tablename__ = "test_widgets"
    name: Mapped[str] = mapped_column(String(50))


class WidgetRepository(BaseRepository[Widget]):
    model = Widget


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Widget.__table__.create)  # type: ignore[attr-defined]
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_naming_convention_applied() -> None:
    assert Widget.__table__.primary_key.name == "pk_test_widgets"  # type: ignore[attr-defined]


async def test_add_get_and_defaults(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        repo = WidgetRepository(session)
        actor = uuid.uuid4()
        widget = await repo.add(Widget(name="a", created_by=actor))
        await session.commit()
        assert widget.id.version == 7
        assert widget.version == 1
        assert widget.created_at is not None
        fetched = await repo.get(widget.id)
        assert fetched is not None
        assert fetched.created_by == actor
        assert await repo.exists(widget.id)


async def test_soft_deleted_rows_are_hidden(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        repo = WidgetRepository(session)
        widget = await repo.add(Widget(name="gone"))
        actor = uuid.uuid4()
        await repo.soft_delete(widget, actor_id=actor)
        await session.commit()
        assert await repo.get(widget.id) is None
        assert not await repo.exists(widget.id)
        hidden = await repo.get(widget.id, include_deleted=True)
        assert hidden is not None
        assert hidden.updated_by == actor
        with pytest.raises(NotFoundError):
            await repo.get_or_raise(widget.id)


async def test_keyset_pagination_newest_first_and_capped(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        repo = WidgetRepository(session)
        created = [await repo.add(Widget(name=f"w{i}")) for i in range(5)]
        await session.commit()
        first = await repo.list_page(limit=2)
        assert [w.name for w in first] == ["w4", "w3"]
        second = await repo.list_page(limit=2, before_id=first[-1].id)
        assert [w.name for w in second] == ["w2", "w1"]
        assert len(await repo.list_page(limit=10_000)) == len(created) <= MAX_PAGE_SIZE


async def test_optimistic_lock_rejects_stale_write(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as s1:
        widget = await WidgetRepository(s1).add(Widget(name="v1"))
        await s1.commit()
    async with factory() as a, factory() as b:
        wa = await WidgetRepository(a).get_or_raise(widget.id)
        wb = await WidgetRepository(b).get_or_raise(widget.id)
        wa.name = "from-a"
        await a.commit()  # version 1 -> 2
        wb.name = "from-b"  # still believes version 1
        with pytest.raises(StaleDataError):
            await b.commit()
