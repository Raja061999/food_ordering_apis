"""
PURPOSE:    Mark every response under personal-data path prefixes `Cache-Control: no-store` (+ `Pragma: no-cache`),
            ERROR responses included (a router dependency's headers are lost when an exception handler builds the
            error response).
LAYER:      core / middleware
DEPENDS ON: starlette (pure ASGI)
USED BY:    app.api.customer_app (cart, guest cart, profile, addresses)
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class NoStoreMiddleware:
    """Pure ASGI: rewrites the response-start headers for matching paths (no body buffering)."""

    def __init__(self, app: ASGIApp, *, prefixes: tuple[str, ...]) -> None:
        self.app = app
        self.prefixes = prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        root = scope.get("root_path", "")
        relative = path[len(root) :] if root and path.startswith(root) else path
        if scope["type"] != "http" or not relative.startswith(self.prefixes):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Pragma"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_no_store)
