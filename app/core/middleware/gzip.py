"""
PURPOSE:    Response compression for payloads >= GZIP_MIN_BYTES.
LAYER:      core / middleware
DEPENDS ON: starlette GZipMiddleware (already pure ASGI and streaming-aware)
USED BY:    app.core.middleware.install_middleware

PERF: small JSON bodies are not worth the CPU; product lists and exports compress 5-10x.
Starlette skips `text/event-stream` (SSE) and responses that already carry Content-Encoding.
Because it sits INSIDE the access log, the logged `bytes` are bytes on the wire (compressed).
"""

from __future__ import annotations

from starlette.middleware.gzip import GZipMiddleware

__all__ = ["GZipMiddleware"]
