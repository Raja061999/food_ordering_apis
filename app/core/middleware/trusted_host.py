"""
PURPOSE:    Host-header whitelist (blocks host-header injection / cache poisoning) and HTTP -> HTTPS redirect.
LAYER:      core / middleware (pure ASGI)
DEPENDS ON: core.config, core.surfaces, core.responses
USED BY:    app.core.middleware.install_middleware

Own implementation instead of Starlette's TrustedHost/HTTPSRedirect because we need (a) the standard error
envelope instead of a plain-text body and (b) an exemption for /health/*: kubelet probes call the pod by IP
over plain HTTP, and must not be redirected or rejected.
Behind a load balancer run uvicorn/gunicorn with `--proxy-headers` so `scheme` reflects X-Forwarded-Proto.
"""

from __future__ import annotations

from starlette.datastructures import URL, Headers
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.common.static_data.error_codes import ErrorCode
from app.core.config import Settings
from app.core.context import get_request_context
from app.core.logging import LoggerName, get_logger
from app.core.responses import error_response
from app.core.surfaces import is_probe_path

security_log = get_logger(LoggerName.SECURITY)


def host_allowed(host: str, patterns: list[str]) -> bool:
    """Match `host` (port stripped) against exact names and `*.example.com` wildcards; `*` allows any."""
    for pattern in patterns:
        if pattern in ("*", host):
            return True
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
    return False


class TrustedHostMiddleware:
    """Reject requests whose Host header is not whitelisted (400 HOST_NOT_ALLOWED)."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.allowed = settings.ALLOWED_HOSTS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_probe_path(scope["path"]):
            await self.app(scope, receive, send)
            return
        host = Headers(scope=scope).get("host", "").split(":")[0].lower()
        if host_allowed(host, self.allowed):
            await self.app(scope, receive, send)
            return
        ctx = get_request_context()
        security_log.warning("security.host_rejected", host=host[:255])
        response = error_response(ErrorCode.HOST_NOT_ALLOWED, request_id=ctx.request_id if ctx else None)
        await response(scope, receive, send)


class HTTPSRedirectMiddleware:
    """308-redirect plain HTTP to HTTPS (308 keeps method + body, unlike 301/302)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("scheme") == "https" or is_probe_path(scope["path"]):
            await self.app(scope, receive, send)
            return
        url = URL(scope=scope).replace(scheme="https")
        if url.port == 80:
            url = url.replace(port=None)
        await RedirectResponse(str(url), status_code=308)(scope, receive, send)
