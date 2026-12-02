"""
PURPOSE:    One structured `access` log line per HTTP request: method, path, route template, status, latency_ms,
            bytes, query_count, db_time_ms, cache hits/misses, N+1 suspects. WARN on slow requests / 5xx.
            In dev/test, adds X-DB-Query-Count and X-DB-Time-Ms response headers.
LAYER:      core / middleware (pure ASGI)
DEPENDS ON: core.context (counters filled by core.db_profiler), core.config, core.logging
USED BY:    app.core.middleware.install_middleware
"""

from __future__ import annotations

import time

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.context import get_request_context
from app.core.logging import LoggerName, get_logger
from app.core.metrics import HTTP_DURATION, HTTP_REQUESTS, UNMATCHED_ROUTE

log = get_logger(LoggerName.ACCESS)


class AccessLogMiddleware:
    """
    Times the request and emits the access log line after the response body has been fully sent.

    PERF: the DB counters are read from the shared RequestContext, so this costs a few attribute reads.
    Note: X-DB-* headers reflect queries run before the response *started*; for a streaming response,
    queries issued while streaming appear only in the log line (headers are already on the wire).
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.slow_ms = settings.SLOW_REQUEST_MS
        self.expose_db_headers = settings.expose_db_headers
        self.excluded = frozenset(settings.ACCESS_LOG_EXCLUDE_PATHS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        # Captured up front: Mount rewrites scope["root_path"] while routing.
        method: str = scope["method"]
        path: str = scope["path"]
        status = 500
        bytes_sent = 0
        ctx = get_request_context()

        async def send_wrapper(message: Message) -> None:
            nonlocal status, bytes_sent
            if message["type"] == "http.response.start":
                status = message["status"]
                if self.expose_db_headers and ctx is not None:
                    headers = MutableHeaders(scope=message)
                    headers["X-DB-Query-Count"] = str(ctx.db.query_count)
                    headers["X-DB-Time-Ms"] = f"{ctx.db.total_ms:.2f}"
            elif message["type"] == "http.response.body":
                bytes_sent += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_s = time.perf_counter() - start
            # RULE: label by route TEMPLATE only (bounded cardinality); unmatched paths share one label.
            route = (ctx.route if ctx else None) or UNMATCHED_ROUTE
            HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
            HTTP_DURATION.labels(method=method, route=route).observe(elapsed_s)
            if path not in self.excluded:
                self._emit(method, path, status, bytes_sent, (time.perf_counter() - start) * 1000.0, scope)

    def _emit(self, method: str, path: str, status: int, bytes_sent: int, latency_ms: float, scope: Scope) -> None:
        ctx = get_request_context()
        client = scope.get("client")
        fields: dict[str, object] = {
            "method": method,
            "path": path,
            "status": status,
            "latency_ms": round(latency_ms, 2),
            "bytes": bytes_sent,
            "client_ip": client[0] if client else None,
            "query_count": ctx.db.query_count if ctx else 0,
            "db_time_ms": round(ctx.db.total_ms, 2) if ctx else 0.0,
            "cache_hits": ctx.cache_hits if ctx else 0,
            "cache_misses": ctx.cache_misses if ctx else 0,
        }
        if ctx and ctx.db.n_plus_one_suspects:
            fields["n_plus_one_suspects"] = ctx.db.n_plus_one_suspects
        if status >= 500:
            log.error("http.request", **fields)
        elif latency_ms >= self.slow_ms:
            log.warning("http.request", slow=True, slow_threshold_ms=self.slow_ms, **fields)
        else:
            log.info("http.request", **fields)
