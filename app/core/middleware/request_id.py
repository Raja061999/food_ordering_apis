"""
PURPOSE:    Outermost middleware. Assigns/propagates the request id (X-Request-ID), extracts the W3C trace id,
            and binds a fresh RequestContext (incl. zeroed DB counters) for the lifetime of the request.
LAYER:      core / middleware (pure ASGI, see middleware/__init__.py for why)
DEPENDS ON: core.context
USED BY:    every log line (request_id), db_profiler (counters), access_log (reads context)
"""

from __future__ import annotations

import re
import uuid

from opentelemetry import trace
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.context import RequestContext, reset_request_context, set_request_context

REQUEST_ID_HEADER = "X-Request-ID"
# SAFETY: only accept a client-supplied id that cannot inject into logs (no spaces/newlines, bounded length).
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
# W3C traceparent: version-traceid-parentid-flags
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")


def _new_request_id() -> str:
    return uuid.uuid4().hex


class RequestIdMiddleware:
    """
    Bind request context for HTTP requests.

    ASYNC/SAFETY: the context is set in THIS task and reset in `finally`. Because this is pure ASGI, the
    downstream app runs in the same task, so contextvars set here are visible all the way down
    (and the RequestContext object is shared by reference with any copied contexts).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        incoming = headers.get(REQUEST_ID_HEADER)
        request_id = incoming if incoming and _VALID_REQUEST_ID.match(incoming) else _new_request_id()
        trace_match = _TRACEPARENT.match(headers.get("traceparent", ""))

        ctx = RequestContext(
            request_id=request_id,
            scope=scope,
            trace_id=trace_match.group(1) if trace_match else None,
        )
        token = set_request_context(ctx)
        # Lets you search Jaeger by the id a client reports (no-op when tracing is off).
        trace.get_current_span().set_attribute("request.id", request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            reset_request_context(token)
