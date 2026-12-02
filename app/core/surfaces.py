"""
PURPOSE:    The two API surfaces (customer, admin) and their URL prefixes, in one place.
LAYER:      core
DEPENDS ON: stdlib only
USED BY:    app.main (mount points), core.middleware.cors (per-surface origins), core.middleware.rate_limit
            (route groups), core.middleware.security_headers (docs CSP); Phase 2 JWT audiences.
"""

from __future__ import annotations

from enum import StrEnum

API_V1_PREFIX = "/api/v1"
HEALTH_PREFIX = "/health"
DOCS_SUFFIXES = ("/docs", "/docs/oauth2-redirect", "/openapi.json")


class Surface(StrEnum):
    """An API surface. The value doubles as the JWT `aud` claim from Phase 2."""

    CUSTOMER = "customer"
    ADMIN = "admin"

    @property
    def prefix(self) -> str:
        """Mount path, e.g. `/api/v1/admin`."""
        return f"{API_V1_PREFIX}/{self.value}"


def surface_for_path(path: str) -> Surface | None:
    """Which surface a raw request path belongs to (None for /health and unknown paths)."""
    for surface in Surface:
        if path == surface.prefix or path.startswith(surface.prefix + "/"):
            return surface
    return None


def is_health_path(path: str) -> bool:
    """Probe endpoints: exempt from host checks, HTTPS redirect and rate limiting (kubelet calls them by pod IP)."""
    return path == HEALTH_PREFIX or path.startswith(HEALTH_PREFIX + "/")


METRICS_PATH = "/metrics"


def is_probe_path(path: str) -> bool:
    """Health probes and the metrics scrape: called by kubelet / Prometheus by pod IP over plain HTTP."""
    return is_health_path(path) or path == METRICS_PATH


def is_docs_path(path: str) -> bool:
    """Swagger UI / OpenAPI JSON paths of either surface."""
    return surface_for_path(path) is not None and path.endswith(DOCS_SUFFIXES)
