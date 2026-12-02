"""
PURPOSE:    Reject request bodies above BODY_LIMIT_BYTES (default 1 MB) with 413, both when Content-Length
            declares it up front and when a chunked/streamed body exceeds it mid-stream.
LAYER:      core / middleware (pure ASGI)
DEPENDS ON: core.config, core.responses
USED BY:    app.core.middleware.install_middleware

RULE: upload routes never carry file bytes in the primary flow (clients PUT parts straight to S3 via presigned
      URLs), so 1 MB is enough for every JSON endpoint. The streamed-upload fallback (Phase 3) registers a
      per-path override via `overrides`.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode
from app.core.config import Settings
from app.core.context import get_request_context
from app.core.responses import error_response


class BodyTooLargeError(HTTPException):
    """
    Raised from the wrapped `receive` when the byte budget is exhausted mid-stream.

    It is an HTTPException(413) on purpose: it surfaces inside the route while the body is being read, where
    the app's exception handlers turn it into the 413 envelope. A plain Exception would be caught by
    Starlette's ServerErrorMiddleware first and become a misleading 500.
    """

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=ERROR_SPECS[ErrorCode.PAYLOAD_TOO_LARGE].message)


class BodyLimitMiddleware:
    """
    Enforce a maximum request body size without buffering the body.

    Params:
        overrides: path-prefix -> byte limit, for the few routes that legitimately accept more.
    """

    def __init__(self, app: ASGIApp, settings: Settings, overrides: dict[str, int] | None = None) -> None:
        self.app = app
        self.default_limit = settings.BODY_LIMIT_BYTES
        self.overrides = overrides or {}

    def _limit_for(self, path: str) -> int:
        for prefix, limit in self.overrides.items():
            if path.startswith(prefix):
                return limit
        return self.default_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for(scope["path"])

        # STEP 1: cheap reject on a declared Content-Length.
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send)
            return

        # STEP 2: count bytes as the app reads them (covers chunked bodies and lying Content-Length).
        received = 0
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLargeError
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except BodyTooLargeError:
            # Reached only if no exception handler below converted it (e.g. raised outside a route).
            if response_started:  # pragma: no cover
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        ctx = get_request_context()
        response = error_response(
            ErrorCode.PAYLOAD_TOO_LARGE,
            request_id=ctx.request_id if ctx else None,
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)
