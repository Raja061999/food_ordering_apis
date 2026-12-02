"""
PURPOSE:    Dev-only diagnostic endpoints that deliberately misbehave, to prove the observability stack works:
            an N+1 query pattern, a slow query, and an unhandled exception.
LAYER:      api (admin surface)
DEPENDS ON: core.db (session), core.responses, core.middleware.errors (Swagger error examples)
USED BY:    api.admin_app, mounted only when DEBUG_ROUTES_ENABLED=true (forbidden in prod by Settings)

RULE: permission `debug:read` (SUPER_ADMIN by default); the routes never exist in prod.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.error_codes import ErrorCode
from app.core.db import get_session
from app.core.exceptions import AppError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.modules.rbac.dependencies import require_permissions

router = APIRouter(prefix="/debug", tags=["Admin - Debug"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
_ERRORS = responses_for(ErrorCode.BAD_REQUEST, ErrorCode.VALIDATION_ERROR, ErrorCode.RATE_LIMITED)


class QueryDemoResult(BaseModel):
    """What the demo endpoint did."""

    queries_executed: int = Field(description="Number of SQL statements the endpoint issued", examples=[12])
    n_plus_one_threshold: int = Field(description="DB_N_PLUS_ONE_THRESHOLD in effect", examples=[10])


class SlowQueryResult(BaseModel):
    """Slow-query demo outcome."""

    slept_ms: int = Field(description="Server-side pg_sleep duration", examples=[250])
    slow_threshold_ms: float = Field(description="DB_SLOW_MS in effect", examples=[200])


@router.get(
    "/n-plus-one",
    summary="Trigger the N+1 detector",
    description=(
        "Simulates the classic N+1 bug: one 'list' query, then one query per row, all with the SAME SQL "
        "fingerprint. With `n` above `DB_N_PLUS_ONE_THRESHOLD` the profiler logs `db.possible_n_plus_one` "
        "(WARN, logger `db.profiler`) and the access log lists the fingerprint in `n_plus_one_suspects`.\n\n"
        "Who can call: anyone, dev/test only (route is not mounted in prod).\n"
        "Required permission: `debug:read`.\n"
        "Side effects: none (read-only `SELECT` of literals, no tables needed).\n"
        "Pattern: none. This exists to prove the DB profiler (SPEC 2.4)."
    ),
    operation_id="admin_debug_n_plus_one",
    response_model=Envelope[QueryDemoResult],
    responses=_ERRORS,
)
@require_permissions("debug:read")
async def n_plus_one(
    request: Request,
    session: SessionDep,
    n: Annotated[int, Query(ge=1, le=100, description="Per-row queries to issue", examples=[12])] = 12,
) -> dict[str, Any]:
    """Issue 1 list query + `n` identical per-row queries."""
    # STEP 1: the "list" query. CAST because asyncpg cannot infer the type of a bare `SELECT $1` (it assumes text).
    await session.execute(text("SELECT CAST(:n AS integer) AS total"), {"n": n})
    # STEP 2: the N+1 bug, one query per item (what a lazy-loaded relationship does in a loop).
    for i in range(n):
        await session.execute(text("SELECT CAST(:item_id AS integer) AS id, 'detail' AS kind"), {"item_id": i})
    threshold = request.state.container.settings.DB_N_PLUS_ONE_THRESHOLD
    return ok({"queries_executed": 1 + n, "n_plus_one_threshold": threshold})


@router.get(
    "/slow-query",
    summary="Trigger the slow-query warning",
    description=(
        "Runs `SELECT pg_sleep(...)` for `DB_SLOW_MS + 50 ms` so the profiler logs `db.slow_query` (WARN) "
        "with the calling function.\n\n"
        "Who can call: an admin holding `debug:read` (SUPER_ADMIN by default); dev/test only.\n"
        "Required permission: `debug:read`.\n"
        "Business rule: PostgreSQL only; other dialects return 400."
    ),
    operation_id="admin_debug_slow_query",
    response_model=Envelope[SlowQueryResult],
    responses=_ERRORS,
)
@require_permissions("debug:read")
async def slow_query(request: Request, session: SessionDep) -> dict[str, Any]:
    """Sleep in Postgres just past the slow-query threshold."""
    if session.get_bind().dialect.name != "postgresql":
        raise AppError("slow-query demo requires PostgreSQL")
    slow_ms: float = request.state.container.settings.DB_SLOW_MS
    sleep_ms = int(slow_ms) + 50
    await session.execute(text("SELECT pg_sleep(:s)"), {"s": sleep_ms / 1000})
    return ok({"slept_ms": sleep_ms, "slow_threshold_ms": slow_ms})


@router.get(
    "/boom",
    summary="Raise an unhandled exception",
    description=(
        "Raises `RuntimeError` to prove the global handler returns a 500 envelope with `request_id` and no "
        "stack trace, while the traceback is logged server-side exactly once.\n\n"
        "Who can call: an admin holding `debug:read` (SUPER_ADMIN by default); dev/test only.\n"
        "Required permission: `debug:read`."
    ),
    operation_id="admin_debug_boom",
    response_model=Envelope[None],
    responses=responses_for(ErrorCode.INTERNAL_ERROR),
)
@require_permissions("debug:read")
async def boom() -> dict[str, Any]:
    """Always fails."""
    raise RuntimeError("deliberate failure from /debug/boom")


class EchoSizeResult(BaseModel):
    """Size of the body the server read."""

    received_bytes: int = Field(description="Bytes read from the request body", examples=[512])


@router.post(
    "/echo-size",
    summary="Read the request body and report its size",
    description=(
        "Streams the raw request body and returns its length. Used to prove `BodyLimitMiddleware` rejects "
        "oversized bodies with **413** even when they are sent chunked without a `Content-Length` header.\n\n"
        "Who can call: an admin holding `debug:read` (SUPER_ADMIN by default); dev/test only.\n"
        "Required permission: `debug:read`.\n"
        "Business rule: bodies above `BODY_LIMIT_BYTES` (default 1 MB) are rejected before being buffered."
    ),
    operation_id="admin_debug_echo_size",
    response_model=Envelope[EchoSizeResult],
    responses=responses_for(ErrorCode.PAYLOAD_TOO_LARGE, ErrorCode.RATE_LIMITED),
)
@require_permissions("debug:read")
async def echo_size(request: Request) -> dict[str, Any]:
    """Count body bytes as they stream in (never holds more than one chunk)."""
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
    return ok({"received_bytes": size})
