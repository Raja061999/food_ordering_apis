"""
PURPOSE:    @retry_on_conflict: re-run a use case when an optimistic-lock (or unique-insert) race lost.
LAYER:      common
DEPENDS ON: SQLAlchemy exceptions, core.exceptions
USED BY:    modules.catalog.service (outlet variant overrides); later inventory, prices, menus (SPEC 2.7)
            @retry_on_transient_db: flags + coupon admin writes (Phase 4a)
"""

from __future__ import annotations

import asyncio
import functools
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import StaleVersionError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork

log = get_logger()


class _HasUow(Protocol):
    uow: UnitOfWork


def retry_on_conflict[T](
    attempts: int = 3, base_delay_s: float = 0.02
) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """
    PATTERN: Decorator. Wraps a service method so a lost optimistic-lock race is retried from scratch.

    WHY: two cashiers toggling the same item's availability: the second UPDATE ... WHERE version = :seen matches 0
        rows (StaleDataError). Re-reading and re-applying is correct for "set to X" writes, and far cheaper than
        pessimistic locks on hot catalog rows. A concurrent first INSERT of the same unique key (IntegrityError)
        is the same race in disguise.

    HOW TO EXTEND: put it OUTSIDE @audit_log (the audited body must re-run, re-read and re-snapshot):
        @retry_on_conflict()
        @audit_log(...)
        async def set_override(self, *, ...): ...
      Use it only for idempotent "set" semantics. When the CLIENT sent an explicit version, raise
      StaleVersionError inside the method instead (no retry: the client's view is stale).

    USED BY: CatalogService.set_override.
    """

    def decorator(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(self: _HasUow, *args: Any, **kwargs: Any) -> T:
            for attempt in range(1, attempts + 1):
                try:
                    return await fn(self, *args, **kwargs)
                except (StaleDataError, IntegrityError) as exc:
                    if isinstance(exc, IntegrityError) and "unique" not in str(exc.orig).lower():
                        raise
                    await self.uow.rollback()
                    if attempt == attempts:
                        log.warning("retry_on_conflict.exhausted", fn=fn.__qualname__, attempts=attempts)
                        raise StaleVersionError("Concurrent update kept conflicting. Please retry.") from exc
                    log.info("retry_on_conflict.retrying", fn=fn.__qualname__, attempt=attempt)
                    # SAFETY: jitter de-synchronizes the competing writers.
                    await asyncio.sleep(base_delay_s * (2 ** (attempt - 1)) * (0.5 + secrets.randbelow(1000) / 1000))
            raise AssertionError("unreachable")

        return wrapper

    return decorator


def retry_on_transient_db[T](
    attempts: int = 3, base_delay_s: float = 0.05
) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """
    PATTERN: Decorator. Re-runs a WHOLE transaction that Postgres aborted for a transient reason (deadlock 40P01,
        serialization 40001, lock timeout 55P03, statement timeout 57014), then gives up with 503 + Retry-After.

    WHY: a deadlock victim's transaction was rolled back entirely; running it again a few ms later almost always
        succeeds, and the caller never sees the race. Retrying blindly is only correct when re-running is SAFE.

    HOW TO EXTEND: ONLY for transactions that are safe to repeat: version-guarded writes (a stale version is caught
        on the retry), idempotent "set" semantics, or requests carrying an Idempotency-Key (Phase 5). Never around
        external side effects (payments, SMS) or non-idempotent inserts without a key. Put it OUTSIDE @audit_log.

    USED BY: FlagAdminService writes, CouponAdminService version-guarded writes.
    """
    from app.core.db_errors import TransientDatabaseError, transient_reason  # noqa: PLC0415 - avoid cycle at load
    from app.core.metrics import DB_TRANSIENT_RETRIES  # noqa: PLC0415

    def decorator(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(self: _HasUow, *args: Any, **kwargs: Any) -> T:
            for attempt in range(1, attempts + 1):
                try:
                    return await fn(self, *args, **kwargs)
                except Exception as exc:
                    reason = transient_reason(exc)
                    if reason is None:
                        raise
                    await self.uow.rollback()
                    DB_TRANSIENT_RETRIES.labels(
                        reason=reason, outcome="retried" if attempt < attempts else "gave_up"
                    ).inc()
                    if attempt == attempts:
                        log.warning("db.transient_exhausted", fn=fn.__qualname__, reason=reason, attempts=attempts)
                        raise TransientDatabaseError(reason) from exc
                    log.info("db.transient_retry", fn=fn.__qualname__, reason=reason, attempt=attempt)
                    await asyncio.sleep(base_delay_s * (2 ** (attempt - 1)) * (0.5 + secrets.randbelow(1000) / 1000))
            raise AssertionError("unreachable")

        return wrapper

    return decorator
