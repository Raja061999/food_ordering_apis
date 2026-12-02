"""
PURPOSE:    Liveness and readiness probes for k8s / load balancers.
LAYER:      api (root app, outside both surfaces)
DEPENDS ON: core.container (DB engine, Redis), core.responses
USED BY:    app.main (included on the root app); k8s livenessProbe/readinessProbe

RULE: liveness never touches dependencies (a DB outage must not make k8s restart healthy pods);
      readiness checks every hard dependency with a timeout and returns 503 if any is down, so the pod is
      taken out of the Service until it recovers.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.common.static_data.error_codes import ErrorCode
from app.core.container import AppContainer
from app.core.responses import Envelope, ErrorItem, JSONBytesResponse, error_body, ok

router = APIRouter(prefix="/health", tags=["Health"])


class CheckStatus(StrEnum):
    """Result of one dependency check."""

    UP = "up"
    DOWN = "down"
    NOT_CONFIGURED = "not_configured"


class DependencyCheck(BaseModel):
    """Outcome of probing one dependency."""

    status: CheckStatus = Field(description="up | down | not_configured", examples=["up"])
    latency_ms: float | None = Field(default=None, description="Round-trip time of the probe", examples=[1.7])
    error: str | None = Field(
        default=None, description="Exception class only, never the message", examples=["ConnectionError"]
    )


class ReadinessReport(BaseModel):
    """Per-dependency readiness."""

    database: DependencyCheck
    redis: DependencyCheck
    kafka: DependencyCheck
    s3: DependencyCheck


class Liveness(BaseModel):
    """Process liveness."""

    status: str = Field(examples=["alive"])


async def _probe(fn: Callable[[], Awaitable[Any]], timeout_s: float) -> DependencyCheck:
    start = time.perf_counter()
    try:
        await asyncio.wait_for(fn(), timeout=timeout_s)
    except Exception as exc:  # noqa: BLE001 - any failure means "down"; class name is reported, not details
        return DependencyCheck(status=CheckStatus.DOWN, error=type(exc).__name__)
    return DependencyCheck(status=CheckStatus.UP, latency_ms=round((time.perf_counter() - start) * 1000, 2))


async def _db_ping(container: AppContainer) -> None:
    async with container.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _redis_ping(container: AppContainer) -> None:
    await container.redis.ping()


async def _s3_ping(container: AppContainer) -> None:
    await container.storage.ping(container.settings.S3_BUCKET)


@router.get(
    "/live",
    summary="Liveness probe",
    description=(
        "Returns 200 while the process can serve HTTP. Checks no dependencies by design.\n\n"
        "Who can call: anyone (no auth). Not rate limited; excluded from the access log."
    ),
    operation_id="health_live",
    response_model=Envelope[Liveness],
)
async def live() -> dict[str, Any]:
    """Liveness: the event loop is responsive."""
    return ok({"status": "alive"})


@router.get(
    "/ready",
    summary="Readiness probe",
    description=(
        "Checks PostgreSQL (`SELECT 1`) and Redis (`PING`) concurrently, each with "
        "`HEALTH_CHECK_TIMEOUT_S`. Returns **200** when all configured dependencies are up, otherwise **503** "
        "with the per-dependency report in `data`.\n\n"
        "S3 (`HEAD bucket`) is REPORTED but not required: uploads/downloads fail with 503 STORAGE_UNAVAILABLE while "
        "the rest of the API keeps serving, so an S3 outage must not take pods out of rotation. Kafka reports "
        "`not_configured` until the outbox publisher lands.\n\n"
        "Who can call: anyone (no auth). Not rate limited."
    ),
    operation_id="health_ready",
    response_model=Envelope[ReadinessReport],
    responses={503: {"model": Envelope[ReadinessReport], "description": "A dependency is down"}},
)
async def ready(request: Request) -> JSONBytesResponse:
    """Readiness: every hard dependency answered within the timeout."""
    container: AppContainer = request.state.container
    timeout = container.settings.HEALTH_CHECK_TIMEOUT_S
    db, redis, s3 = await asyncio.gather(
        _probe(lambda: _db_ping(container), timeout),
        _probe(lambda: _redis_ping(container), timeout),
        _probe(lambda: _s3_ping(container), timeout),
    )
    report = ReadinessReport(
        database=db,
        redis=redis,
        kafka=DependencyCheck(status=CheckStatus.NOT_CONFIGURED),
        s3=s3,
    )
    data = report.model_dump(exclude_none=True, mode="json")
    down = [name for name, check in (("database", db), ("redis", redis)) if check.status is CheckStatus.DOWN]
    if not down:
        return JSONBytesResponse(ok(data, message="ready"))
    body = error_body(
        ErrorCode.SERVICE_UNAVAILABLE,
        message="not ready",
        errors=[
            ErrorItem(code=ErrorCode.SERVICE_UNAVAILABLE.value, field=name, detail=f"{name} is down") for name in down
        ],
    )
    body["data"] = data
    return JSONBytesResponse(body, status_code=503)
