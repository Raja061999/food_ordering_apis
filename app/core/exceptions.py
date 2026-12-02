"""
PURPOSE:    Domain/application exception hierarchy. Services raise these; core.middleware.errors turns them into
            the standard envelope with the right HTTP status. No HTTP concepts leak into services.
LAYER:      core
DEPENDS ON: static_data.error_codes, core.responses
USED BY:    every service/repository (raise), core.middleware.errors (handle)
"""

from __future__ import annotations

from typing import Any

from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode
from app.core.responses import ErrorItem


class AppError(Exception):
    """
    Base for all expected, client-attributable errors.

    Params:
        message: safe human-readable message (defaults to the code's catalogue message).
        errors:  optional per-field details.
        headers: extra response headers (e.g. Retry-After).
        data:    optional machine-readable payload for the envelope's `data` (e.g. the new price on PRICE_CHANGED);
                 must be JSON-ready and never contain internals.
    """

    code: ErrorCode = ErrorCode.BAD_REQUEST

    def __init__(
        self,
        message: str | None = None,
        *,
        errors: list[ErrorItem] | None = None,
        headers: dict[str, str] | None = None,
        data: Any = None,
    ) -> None:
        self.message = message or ERROR_SPECS[self.code].message
        self.errors = errors
        self.headers = headers
        self.data = data
        super().__init__(self.message)

    @property
    def http_status(self) -> int:
        """HTTP status derived from the error-code catalogue."""
        return ERROR_SPECS[self.code].http_status


class NotFoundError(AppError):
    """Resource missing OR not owned by the caller (RULE: IDOR -> 404, never 403, to avoid id probing)."""

    code = ErrorCode.NOT_FOUND


class ConflictError(AppError):
    """State conflict: optimistic-lock failure, duplicate, invalid state transition."""

    code = ErrorCode.CONFLICT


class UnauthorizedError(AppError):
    """Missing/invalid credentials."""

    code = ErrorCode.UNAUTHORIZED


class ForbiddenError(AppError):
    """Authenticated but lacking permission."""

    code = ErrorCode.FORBIDDEN


class ServiceUnavailableError(AppError):
    """A required dependency (DB, Redis, gateway) is down and there is no graceful fallback."""

    code = ErrorCode.SERVICE_UNAVAILABLE


class StaleVersionError(ConflictError):
    """Optimistic-lock failure: the client's `version` is not the current one."""

    code = ErrorCode.STALE_VERSION


class InvalidInputError(AppError):
    """Semantically invalid input that passed schema validation (e.g. an unknown permission code)."""

    code = ErrorCode.VALIDATION_ERROR
