"""
PURPOSE:    Classify TRANSIENT database errors (worth retrying the whole transaction) by SQLSTATE, and the 503 error the
            API surfaces when retrying did not help.
LAYER:      core
DEPENDS ON: SQLAlchemy exceptions, core.exceptions
USED BY:    common.retry (@retry_on_transient_db), core.middleware.errors (503 mapping), consumers (retryable)

Transient (the same statement can succeed a moment later; the failed transaction was rolled back entirely):
  40P01 deadlock_detected        two transactions locked rows in opposite order; Postgres killed one
  40001 serialization_failure    REPEATABLE READ / SERIALIZABLE conflict
  55P03 lock_not_available       lock_timeout expired (a hot row)
  57014 query_canceled           statement_timeout expired (a slow moment)
"""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError

from app.core.exceptions import ServiceUnavailableError

TRANSIENT_SQLSTATES: dict[str, str] = {
    "40P01": "deadlock_detected",
    "40001": "serialization_failure",
    "55P03": "lock_not_available",
    "57014": "query_canceled",
}


def sqlstate_of(exc: BaseException) -> str | None:
    """SQLSTATE of a DBAPIError (asyncpg via SQLAlchemy keeps it on `.orig` or its cause)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for candidate in (current, getattr(current, "orig", None)):
            state = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
            if isinstance(state, str) and len(state) == 5:
                return state
        current = getattr(current, "orig", None) or current.__cause__
    return None


def transient_reason(exc: BaseException) -> str | None:
    """The transient condition's name, or None for any other error."""
    if not isinstance(exc, DBAPIError):
        return None
    state = sqlstate_of(exc)
    return TRANSIENT_SQLSTATES.get(state or "")


class TransientDatabaseError(ServiceUnavailableError):
    """503 + Retry-After: the database was briefly busy (deadlock / lock or statement timeout) and retries ran out."""

    def __init__(self, reason: str = "busy") -> None:
        super().__init__("The service is busy. Please retry in a moment.", headers={"Retry-After": "1"})
        self.reason = reason
