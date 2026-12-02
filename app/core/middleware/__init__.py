"""
PURPOSE:    The ordered HTTP middleware stack (SPEC 2.2), declared in ONE list, outermost first.
LAYER:      core / middleware
DEPENDS ON: every module in this package
USED BY:    app.main.create_app

Why pure ASGI and not Starlette's BaseHTTPMiddleware (`@app.middleware("http")` / `dispatch()`):
  1. contextvars: BaseHTTPMiddleware runs the downstream app in a separate anyio task. Values set downstream
     (e.g. the route the DB profiler attributes queries to) are not visible to the middleware afterwards, and
     values set in the middleware can be observed inconsistently by background work.
     Pure ASGI calls `await self.app(scope, receive, send)` in the SAME task, so the RequestContext bound by
     RequestIdMiddleware is the one the DB profiler mutates and the access log reads.
  2. Streaming: BaseHTTPMiddleware wraps the body in its own stream, and it has had bugs with
     StreamingResponse/background tasks and with client disconnects. Pure ASGI only intercepts the
     `http.response.start` / `http.response.body` messages it cares about and passes the rest through
     untouched, so streamed exports and SSE keep working.
  3. Overhead: no extra task + memory stream per request per middleware.

Order (outermost -> innermost) and why each sits where it does:
  1. RequestId            binds request context first so every later log line (even a 429) has request_id
  2. ServerErrorEnvelope  catch-all: anything that escapes below becomes a 500 envelope with request_id
  3. AccessLog            DELIBERATE DEVIATION from SPEC 2.2, which lists it after GZip: placed here so
                          that requests rejected by host check / rate limit / body limit (400/429/413) are
                          logged too, and `bytes` are measured after compression
  4. SecurityHeaders      applies to every response, including error responses produced further in
  5. SurfaceCORS          answers preflights before host check / rate limiting
  6. TrustedHost          reject bad Host headers before spending a Redis call
  7. HTTPSRedirect        prod only (FORCE_HTTPS)
  8. RateLimit            Redis sliding window; before body parsing so floods are cheap to reject
  9. BodyLimit            413 before the app buffers anything
 10. GZip                 compress what the app produced
 -> routing -> mounted customer_app / admin_app, each with its own exception handlers (errors.py)
"""

from __future__ import annotations

from typing import Any, cast

from starlette.applications import Starlette
from starlette.middleware import _MiddlewareFactory

from app.common.static_data.upload_rules import MAX_UPLOAD_BYTES
from app.core.config import Settings
from app.core.middleware.access_log import AccessLogMiddleware
from app.core.middleware.body_limit import BodyLimitMiddleware
from app.core.middleware.cors import SurfaceCORSMiddleware
from app.core.middleware.errors import ServerErrorEnvelopeMiddleware
from app.core.middleware.gzip import GZipMiddleware
from app.core.middleware.rate_limit import RateLimitMiddleware
from app.core.middleware.request_id import RequestIdMiddleware
from app.core.middleware.security_headers import SecurityHeadersMiddleware
from app.core.middleware.trusted_host import HTTPSRedirectMiddleware, TrustedHostMiddleware
from app.core.surfaces import Surface


def install_middleware(app: Starlette, settings: Settings) -> None:
    """
    Add the stack to `app` in the documented order.

    Starlette's `add_middleware` PREPENDS (the last one added becomes the outermost), so we declare the list
    outermost-first for readability and add it reversed.
    """
    STREAM_UPLOAD_PATHS = tuple(f"{surface.prefix}/uploads/stream" for surface in Surface)  # noqa: N806
    stack: list[tuple[type[Any], dict[str, Any]]] = [
        (RequestIdMiddleware, {}),
        (ServerErrorEnvelopeMiddleware, {}),
        (AccessLogMiddleware, {"settings": settings}),
        (SecurityHeadersMiddleware, {"settings": settings}),
        (SurfaceCORSMiddleware, {"settings": settings}),
        (TrustedHostMiddleware, {"settings": settings}),
    ]
    if settings.FORCE_HTTPS:
        stack.append((HTTPSRedirectMiddleware, {}))
    stack += [
        (RateLimitMiddleware, {"settings": settings}),
        # The streamed-upload fallback is the only route that carries file bytes; the facade enforces the exact
        # per-category limit while reading, this is just the outer bound.
        (BodyLimitMiddleware, {"settings": settings, "overrides": {p: MAX_UPLOAD_BYTES for p in STREAM_UPLOAD_PATHS}}),
        (GZipMiddleware, {"minimum_size": settings.GZIP_MIN_BYTES}),
    ]
    for cls, kwargs in reversed(stack):
        app.add_middleware(cast(_MiddlewareFactory[Any], cls), **kwargs)
