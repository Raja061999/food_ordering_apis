"""
PURPOSE:    Global error handling -> the standard envelope, with error codes from static_data and no stack
            traces to clients. Two parts:
              1. `register_exception_handlers(app)`: FastAPI handlers for AppError / HTTPException /
                 RequestValidationError / Exception. Must be registered on the root app AND on each mounted
                 sub-app, because a mounted FastAPI app has its own exception middleware.
              2. `ServerErrorEnvelopeMiddleware`: pure-ASGI catch-all just inside RequestId, for exceptions
                 raised by middleware or re-raised by Starlette's ServerErrorMiddleware.
LAYER:      core / middleware
DEPENDS ON: core.responses, core.exceptions, core.context, static_data.error_codes
USED BY:    app.main.create_app, api.customer_app, api.admin_app
"""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.common.static_data.error_codes import ERROR_SPECS, STATUS_TO_CODE, ErrorCode
from app.core.context import get_request_context
from app.core.db_errors import transient_reason
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import DB_TRANSIENT_ERRORS
from app.core.responses import Envelope, ErrorItem, error_body, error_response

log = get_logger()

# Marker so the outer middleware does not log an exception a handler has already logged.
_LOGGED_ATTR = "_food_api_logged"


def _request_id() -> str | None:
    ctx = get_request_context()
    return ctx.request_id if ctx else None


async def _app_error_handler(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, AppError)  # noqa: S101  narrowing for mypy; registered only for AppError
    return error_response(
        exc.code,
        message=exc.message,
        errors=exc.errors,
        request_id=_request_id(),
        headers=exc.headers,
        data=exc.data,
    )


async def _http_exception_handler(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    default = ErrorCode.BAD_REQUEST if exc.status_code < 500 else ErrorCode.INTERNAL_ERROR
    code = STATUS_TO_CODE.get(exc.status_code, default)
    # SAFETY: Starlette details for 4xx are generic ("Not Found"); 5xx details are never echoed.
    message = exc.detail if exc.status_code < 500 and isinstance(exc.detail, str) else None
    if message in (None, "Not Found", "Method Not Allowed"):
        message = ERROR_SPECS[code].message
    return error_response(
        code,
        message=message,
        request_id=_request_id(),
        status_code=exc.status_code,
        headers=dict(exc.headers) if exc.headers else None,
    )


async def _validation_handler(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    # SAFETY: never echo `input` back; it may contain a password or OTP.
    items = [
        ErrorItem(
            code=ErrorCode.VALIDATION_ERROR.value,
            field=".".join(str(part) for part in err.get("loc", ())),
            detail=str(err.get("msg", "invalid")),
        )
        for err in exc.errors()
    ]
    return error_response(ErrorCode.VALIDATION_ERROR, errors=items, request_id=_request_id())


async def _unhandled_handler(_: Request, exc: Exception) -> Response:
    reason = transient_reason(exc)
    if reason is not None:
        # A deadlock / lock or statement timeout that no @retry_on_transient_db absorbed: retryable, not a bug.
        DB_TRANSIENT_ERRORS.labels(reason=reason).inc()
        log.warning("db.transient_error", reason=reason, error=type(exc).__name__)
        _mark_logged(exc)
        return error_response(ErrorCode.SERVICE_UNAVAILABLE, request_id=_request_id(), headers={"Retry-After": "1"})
    log.error("unhandled_exception", exc_info=exc)
    _mark_logged(exc)
    return error_response(ErrorCode.INTERNAL_ERROR, request_id=_request_id())


def _mark_logged(exc: BaseException) -> None:
    with contextlib.suppress(AttributeError):  # exceptions with __slots__ cannot be marked
        setattr(exc, _LOGGED_ATTR, True)


def register_exception_handlers(app: FastAPI) -> None:
    """Attach envelope-producing handlers to `app` (call for root and every mounted sub-app)."""
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
    # Exception handler runs in Starlette's ServerErrorMiddleware, which re-raises afterwards;
    # ServerErrorEnvelopeMiddleware below absorbs that re-raise.
    app.add_exception_handler(Exception, _unhandled_handler)


class ServerErrorEnvelopeMiddleware:
    """
    Last line of defence for HTTP requests.

    - Exception and no response started yet: log with traceback, send a 500 envelope.
    - Exception after a response was already sent (Starlette's ServerErrorMiddleware re-raises after calling
      our handler): swallow it, logging only if no handler logged it yet. Uvicorn therefore never prints a
      second, context-free traceback.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            if not getattr(exc, _LOGGED_ATTR, False):
                log.error("unhandled_exception", exc_info=exc, response_started=response_started)
            if not response_started:
                response = error_response(ErrorCode.INTERNAL_ERROR, request_id=_request_id())
                await response(scope, receive, send)


def responses_for(*codes: ErrorCode) -> dict[int | str, dict[str, Any]]:
    """
    OpenAPI `responses=` block with one named envelope example per error code (Swagger standard, SPEC Part 3).

    Codes sharing an HTTP status (e.g. 401 INVALID_CREDENTIALS / TOKEN_EXPIRED / REFRESH_TOKEN_REUSED) are merged
    under that status as separate named examples.

    Usage: `@router.get(..., responses=responses_for(ErrorCode.NOT_FOUND, ErrorCode.RATE_LIMITED))`
    """
    out: dict[int | str, dict[str, Any]] = {}
    for code in codes:
        spec = ERROR_SPECS[code]
        entry = out.setdefault(
            spec.http_status,
            {"model": Envelope[None], "description": "", "content": {"application/json": {"examples": {}}}},
        )
        entry["description"] = f"{entry['description']} / {code.value}".strip(" /")
        entry["content"]["application/json"]["examples"][code.value] = {
            "summary": spec.message,
            "value": error_body(code, request_id="3f9c2a7b1d4e4f6a"),
        }
    return out
