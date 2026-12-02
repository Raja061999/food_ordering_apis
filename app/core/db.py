"""
PURPOSE:    Async SQLAlchemy engine + session factory construction, the request-scoped session dependency,
            and a dev-only EXPLAIN ANALYZE helper.
LAYER:      core / infrastructure
DEPENDS ON: SQLAlchemy 2.0 async, asyncpg, core.config
USED BY:    core.container (builds the engine once), api routers via `get_session`

PERF: pool settings are explicit (pool_size, max_overflow, pool_pre_ping, pool_recycle). With PgBouncer in
      transaction mode, asyncpg's prepared-statement cache must be disabled (statement_cache_size=0).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql import ClauseElement
from starlette.requests import Request

from app.core.config import Settings


def build_engine(settings: Settings) -> AsyncEngine:
    """
    Create the async engine for `settings.DATABASE_URL`.

    Postgres gets pool tuning and a server-side `statement_timeout`; other dialects (SQLite in tests)
    get SQLAlchemy defaults because they do not accept the same pool arguments.
    """
    url = settings.DATABASE_URL.get_secret_value()
    kwargs: dict[str, Any] = {"echo": settings.DB_ECHO}
    if url.startswith("postgresql"):
        kwargs.update(
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            pool_timeout=settings.DB_POOL_TIMEOUT_S,
            pool_recycle=settings.DB_POOL_RECYCLE_S,
            # PERF: pre_ping costs one round-trip per checkout but avoids errors after DB failover/idle kills.
            pool_pre_ping=True,
            connect_args={
                "timeout": settings.DB_POOL_TIMEOUT_S,
                "server_settings": {
                    # SAFETY: runaway queries are cancelled by Postgres instead of pinning a pool slot.
                    "statement_timeout": str(settings.DB_STATEMENT_TIMEOUT_MS),
                    "application_name": settings.APP_NAME,
                },
            },
        )
    return create_async_engine(url, **kwargs)


def build_session_factory(
    engine: AsyncEngine, *, info: dict[str, Any] | None = None
) -> async_sessionmaker[AsyncSession]:
    """
    Session factory; `expire_on_commit=False` so returned ORM objects stay readable after commit. `info` is copied into
    every session's `session.info` (8c-3b: the container puts its process-wide post-commit services there, e.g. the
    menu overlay bumper, so domain code holding only a session can schedule an after-commit side effect).
    """
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False, info=dict(info or {}))


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """
    FastAPI dependency: one AsyncSession per request, closed afterwards.

    Transactions are committed explicitly by the service/unit-of-work (Phase 1b), never implicitly here.
    """
    factory: async_sessionmaker[AsyncSession] = request.state.container.session_factory
    async with factory() as session:
        yield session


async def explain_analyze(session: AsyncSession, statement: ClauseElement | str, *, settings: Settings) -> str:
    """
    Dev-only: run `EXPLAIN (ANALYZE, BUFFERS)` for a statement and return the plan text.

    Raises:
        RuntimeError: in production (ANALYZE actually executes the statement).
    """
    if settings.is_prod:
        raise RuntimeError("explain_analyze is disabled in production")
    if isinstance(statement, str):
        sql = statement
    else:
        sql = str(statement.compile(session.get_bind(), compile_kwargs={"literal_binds": True}))
    result = await session.execute(text(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"))
    return "\n".join(row[0] for row in result)
