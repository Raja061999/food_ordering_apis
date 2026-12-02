"""
PURPOSE:    Request-scoped context (request_id, trace_id, user, audience, route, outlet, DB counters) carried
            in ONE contextvar so logs, the DB profiler and the access log all read the same source of truth.
LAYER:      core (cross-cutting infrastructure)
DEPENDS ON: stdlib contextvars only
USED BY:    core.middleware.request_id (creates it), core.middleware.access_log (reads it),
            core.db_profiler (mutates db counters), core.logging (injects fields into every log line)

Why a single mutable object instead of one contextvar per field:
    contextvars are copied when a new task/thread is spawned (e.g. sync dependencies run in a threadpool,
    SQLAlchemy hops into a greenlet). A *copied* context still points at the same RequestContext object,
    so counters incremented deep inside the DB layer are visible to the access-log middleware at the end
    of the request. Re-binding a contextvar inside a copied context would be silently lost.
"""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

from starlette.types import Scope


@dataclass(slots=True)
class DbStats:
    """Per-request DB counters filled by the profiler and reported by the access log."""

    query_count: int = 0
    total_ms: float = 0.0
    # PERF: fingerprint -> executions in this request; drives the N+1 detector.
    fingerprints: Counter[str] = field(default_factory=Counter)
    n_plus_one_suspects: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RequestContext:
    """
    Everything we know about the in-flight request.

    `scope` is the live ASGI scope. Starlette mutates it in place while routing (sets `route`,
    extends `root_path` on Mount), so reading it lazily gives the route *template* even from
    middleware that wrapped the request before routing happened.
    """

    request_id: str
    scope: Scope | None = None
    trace_id: str | None = None
    user_id: str | None = None
    audience: str | None = None
    outlet_id: str | None = None
    db: DbStats = field(default_factory=DbStats)
    # Filled by the caching proxy from Phase 3; logged by the access log from day one.
    cache_hits: int = 0
    cache_misses: int = 0

    @property
    def route(self) -> str | None:
        """Route template such as `/api/v1/admin/orders/{order_id}` (low-cardinality, safe for metrics)."""
        if self.scope is None:
            return None
        route = self.scope.get("route")
        path_format = getattr(route, "path_format", None)
        if not isinstance(path_format, str):
            return None
        # Mounted sub-apps extend root_path ("/api/v1/admin"); strip any proxy-provided app root.
        root_path: str = self.scope.get("root_path", "")
        app_root: str = self.scope.get("app_root_path", "")
        if app_root and root_path.startswith(app_root):
            root_path = root_path[len(app_root) :]
        return f"{root_path}{path_format}"

    def log_fields(self) -> dict[str, Any]:
        """Fields auto-attached to every log line emitted while this request is active."""
        fields: dict[str, Any] = {"request_id": self.request_id}
        for key in ("trace_id", "user_id", "audience", "outlet_id"):
            value = getattr(self, key)
            if value is not None:
                fields[key] = value
        route = self.route
        if route is not None:
            fields["route"] = route
        return fields


_request_ctx: ContextVar[RequestContext | None] = ContextVar("request_ctx", default=None)


def get_request_context() -> RequestContext | None:
    """Return the active request context, or None outside a request (startup, workers, scripts)."""
    return _request_ctx.get()


def set_request_context(ctx: RequestContext) -> Token[RequestContext | None]:
    """Bind `ctx` for the current task. Always pair with `reset_request_context(token)` in `finally`."""
    return _request_ctx.set(ctx)


def reset_request_context(token: Token[RequestContext | None]) -> None:
    """Restore the previous binding so nothing leaks into the next request on this worker."""
    _request_ctx.reset(token)
