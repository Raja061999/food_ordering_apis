"""
PURPOSE:    CORS with a separate origin whitelist per API surface (customer web/app origins vs admin console).
LAYER:      core / middleware (pure ASGI dispatcher over Starlette's CORSMiddleware)
DEPENDS ON: starlette CORSMiddleware, core.config, core.surfaces
USED BY:    app.core.middleware.install_middleware

Why a dispatcher instead of CORSMiddleware on each mounted sub-app: it keeps CORS at its SPEC 2.2 position
(before host check / rate limit), so preflight OPTIONS requests are answered without consuming rate-limit
budget, and the whole stack stays readable in one ordered list.
"""

from __future__ import annotations

from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings
from app.core.surfaces import Surface, surface_for_path

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
ALLOWED_HEADERS = ("Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID", "traceparent")
EXPOSED_HEADERS = ("X-Request-ID", "Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining")


class SurfaceCORSMiddleware:
    """Route each request to the CORS policy of its surface; paths outside both surfaces get no CORS headers."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app

        def policy(origins: list[str]) -> CORSMiddleware:
            return CORSMiddleware(
                app,
                allow_origins=origins,
                allow_methods=ALLOWED_METHODS,
                allow_headers=ALLOWED_HEADERS,
                expose_headers=EXPOSED_HEADERS,
                # SAFETY: credentials allowed only because origins are an explicit list (prod forbids "*").
                allow_credentials=True,
                max_age=600,
            )

        self.policies: dict[Surface, CORSMiddleware] = {
            Surface.CUSTOMER: policy(settings.CUSTOMER_CORS_ORIGINS),
            Surface.ADMIN: policy(settings.ADMIN_CORS_ORIGINS),
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        surface = surface_for_path(scope["path"]) if scope["type"] == "http" else None
        if surface is None:
            await self.app(scope, receive, send)
            return
        await self.policies[surface](scope, receive, send)
