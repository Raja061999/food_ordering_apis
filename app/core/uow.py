"""
PURPOSE:    Unit of Work: one AsyncSession = one transaction per use case, with explicit commit, automatic rollback,
            a repository registry, and a buffer of domain events to be written to the outbox in the same commit.
LAYER:      core (application infrastructure)
DEPENDS ON: SQLAlchemy AsyncSession / async_sessionmaker
USED BY:    services (via BaseService), facades, routers (get_uow dependency), Kafka consumers

SAFETY: commit is EXPLICIT. Leaving the `async with` block always rolls back whatever was not committed, so an
        early return or exception can never half-apply a use case.
ASYNC:  `after_commit()` callbacks run only after a successful COMMIT (Redis mirrors, notifications). Code that holds
        only the SESSION (e.g. inventory's stock movements) registers through `session_after_commit(session, name,
        cb)`: keyed by name (one callback per name per transaction), run by `commit()` after the UoW's own, dropped
        on rollback.
ASYNC:  events collected with `add_event()` are written to `outbox_events` inside the SAME transaction
        (Transactional Outbox, messaging/outbox.py) and published to Kafka by workers/outbox_publisher.py.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from types import TracebackType
from typing import Any, Self, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from app.core.logging import get_logger

log = get_logger()

RepoT = TypeVar("RepoT")
OutboxWriter = Callable[[AsyncSession, list[Any]], Awaitable[None]]
AfterCommit = Callable[[], Awaitable[None]]
SESSION_HOOKS = "after_commit_hooks"  # session.info key: {name: AfterCommit}


def session_after_commit(session: AsyncSession, name: str, callback: AfterCommit) -> None:
    """
    Run `callback` after this session's next successful COMMIT through a UnitOfWork (the first registration of a
    `name` wins: register a callback that reads its state at run time). Never runs on rollback.
    """
    session.info.setdefault(SESSION_HOOKS, {}).setdefault(name, callback)


def _drop_session_hooks(session: AsyncSession) -> None:
    session.info.pop(SESSION_HOOKS, None)


class UnitOfWork:
    """
    Transaction boundary for one use case.

    Usage:
        async with UnitOfWork(session_factory) as uow:
            order = await uow.repo(OrderRepository).get_or_raise(order_id, for_update=True)
            ...
            await uow.commit()

    Params:
        session_factory: from the AppContainer.
        outbox_writer:   persists pending events in the current transaction (default: the outbox table).
    """

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *, outbox_writer: OutboxWriter | None = None
    ) -> None:
        self._session_factory = session_factory
        self._outbox_writer = outbox_writer
        self._session: AsyncSession | None = None
        self._repos: dict[type[Any], Any] = {}
        self._events: list[Any] = []
        self._after_commit: list[AfterCommit] = []
        self.committed = False

    @property
    def session(self) -> AsyncSession:
        """The active session. Raises outside `async with`."""
        if self._session is None:
            raise RuntimeError("UnitOfWork used outside 'async with'")
        return self._session

    async def __aenter__(self) -> Self:
        self._session = self._session_factory()
        self.committed = False
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        session = self.session
        try:
            # SAFETY: always roll back. After a commit this is a no-op for committed work and discards anything done
            # after it, so nothing can be committed implicitly.
            await session.rollback()
        finally:
            _drop_session_hooks(session)
            await session.close()
            self._session = None
            self._repos.clear()
            self._events.clear()
            self._after_commit.clear()

    def repo(self, repo_cls: type[RepoT]) -> RepoT:
        """Return the repository bound to this UoW's session (one instance per class per UoW)."""
        if repo_cls not in self._repos:
            self._repos[repo_cls] = repo_cls(self.session)  # type: ignore[call-arg]
        repo: RepoT = self._repos[repo_cls]
        return repo

    def add_event(self, event: Any) -> None:
        """Buffer a domain event; it is written to the outbox atomically with the business change on commit."""
        self._events.append(event)

    def after_commit(self, callback: AfterCommit) -> None:
        """
        Run `callback` only after the next successful COMMIT (e.g. mirror a revocation to Redis, deliver an OTP).

        Callbacks never run if the transaction rolls back, so external side effects cannot get ahead of the DB.
        A failing callback is logged and does not undo the commit.
        """
        self._after_commit.append(callback)

    @property
    def pending_events(self) -> tuple[Any, ...]:
        """Events buffered but not yet committed (read-only view)."""
        return tuple(self._events)

    async def commit(self) -> None:
        """
        Write pending events to the outbox (same transaction), then COMMIT.

        Default writer (3b-2): `messaging.outbox.write_outbox_events` (rows in `outbox_events`); tests may inject one.
        """
        # STEP 1: outbox rows join the business transaction (all-or-nothing).
        if self._events:
            writer = self._outbox_writer
            if writer is None:
                # Imported lazily: core must not import messaging at module load (layering + import cycles).
                from app.messaging.outbox import write_outbox_events  # noqa: PLC0415

                writer = write_outbox_events
            await writer(self.session, list(self._events))
        # STEP 2: one COMMIT for both.
        await self.session.commit()
        self._events.clear()
        self.committed = True
        # STEP 3: post-commit side effects, in registration order (the UoW's, then those the session carries).
        hooks: dict[str, AfterCommit] = self.session.info.pop(SESSION_HOOKS, None) or {}
        callbacks, self._after_commit = [*self._after_commit, *hooks.values()], []
        for callback in callbacks:
            try:
                await callback()
            except Exception as exc:  # noqa: BLE001 - the commit already happened; report, don't fail the request
                log.error(
                    "uow.after_commit_failed", callback=getattr(callback, "__qualname__", "?"), error=type(exc).__name__
                )

    async def rollback(self) -> None:
        """Explicit rollback; the UoW may be reused for a new transaction afterwards."""
        await self.session.rollback()
        _drop_session_hooks(self.session)
        self._events.clear()
        self._after_commit.clear()


async def get_uow(request: Request) -> AsyncIterator[UnitOfWork]:
    """FastAPI dependency: a fresh UnitOfWork per request, using the container's session factory."""
    async with UnitOfWork(request.state.container.session_factory) as uow:
        yield uow
