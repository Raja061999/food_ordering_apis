"""
PURPOSE:    GET /metrics (Prometheus exposition) on the ROOT app, hidden from both Swagger documents.
LAYER:      api (root)
DEPENDS ON: prometheus-client, core.config (METRICS_TOKEN / METRICS_ALLOWED_IPS)
USED BY:    Prometheus (docker/prometheus/prometheus.yml scrapes host.docker.internal:8000/metrics)

Access: if METRICS_TOKEN is set, `Authorization: Bearer <token>` is required (constant-time compare); if
METRICS_ALLOWED_IPS is set, the client IP must fall in one of the CIDRs. Either one passing is enough. With neither
configured the endpoint is open, which Settings forbids in prod (startup fails). Exempt from host checks, HTTPS
redirect and rate limiting like the health probes (scrapers call the pod by IP).
"""

from __future__ import annotations

import ipaddress
import os

from fastapi import APIRouter, FastAPI, Request
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, generate_latest
from starlette.responses import Response

from app.core.config import Settings
from app.core.exceptions import ForbiddenError
from app.core.security.errors import AuthenticationRequiredError
from app.core.security.hashing import constant_time_equals

router = APIRouter()


def _registry() -> CollectorRegistry:
    """Aggregate across Gunicorn workers when PROMETHEUS_MULTIPROC_DIR is set (see core/metrics.py)."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        from prometheus_client import multiprocess  # noqa: PLC0415 - only needed in multiprocess mode

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        return registry
    return REGISTRY


def _authorized(request: Request, settings: Settings) -> bool:
    token = settings.METRICS_TOKEN.get_secret_value() if settings.METRICS_TOKEN else None
    networks = [ipaddress.ip_network(cidr, strict=False) for cidr in settings.METRICS_ALLOWED_IPS]
    if token is None and not networks:
        return True  # dev/test only; prod settings validation forbids this
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    if token is not None and scheme.lower() == "bearer" and constant_time_equals(presented.strip(), token):
        return True
    client = request.client.host if request.client else None
    if networks and client:
        try:
            address = ipaddress.ip_address(client)
        except ValueError:
            return False
        return any(address in network for network in networks)
    return False


def register_metrics(app: FastAPI, settings: Settings) -> None:
    """Mount /metrics on the root app."""

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        if not _authorized(request, settings):
            if settings.METRICS_TOKEN and not request.headers.get("authorization"):
                raise AuthenticationRequiredError()
            raise ForbiddenError("Not allowed to read metrics.")
        return Response(generate_latest(_registry()), media_type=CONTENT_TYPE_LATEST)
