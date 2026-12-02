"""
PURPOSE:    Security response headers: HSTS, nosniff, frame denial, referrer policy, permissions policy, and a CSP
            that is strict for JSON APIs and relaxed only as far as Swagger UI needs on the /docs pages.
LAYER:      core / middleware (pure ASGI)
DEPENDS ON: core.config, core.surfaces
USED BY:    app.core.middleware.install_middleware
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.surfaces import is_docs_path

# JSON APIs never render HTML, so nothing may load and nothing may frame us.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
# Swagger UI (FastAPI default) pulls JS/CSS from jsdelivr and uses an inline bootstrap script.
DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


class SecurityHeadersMiddleware:
    """Add security headers to every HTTP response without overwriting ones a route set deliberately."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.static_headers: dict[str, str] = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
        }
        self.force_https = settings.FORCE_HTTPS
        self.hsts = f"max-age={settings.HSTS_MAX_AGE_S}; includeSubDomains; preload"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        csp = DOCS_CSP if is_docs_path(scope["path"]) else API_CSP
        # RULE: HSTS only over HTTPS; browsers ignore it on http, and sending it in local dev pins localhost.
        send_hsts = self.force_https or scope.get("scheme") == "https"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.static_headers.items():
                    headers.setdefault(name, value)
                headers.setdefault("Content-Security-Policy", csp)
                if send_hsts:
                    headers.setdefault("Strict-Transport-Security", self.hsts)
            await send(message)

        await self.app(scope, receive, send_with_headers)
