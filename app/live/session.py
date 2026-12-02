"""
PURPOSE:    One live WebSocket from accept to close (7b, ADR 0030): Origin check -> accept -> the FIRST message must be
            `{"type": "auth", "token": ...}` (within LIVE_AUTH_TIMEOUT_S) -> the feed authorizes the socket and sends a
            snapshot -> live events from the hub, a periodic re-snapshot, heartbeats, a periodic token / session
            re-check, and a close when the token expires.
LAYER:      live (HTTP / WebSocket edge)
DEPENDS ON: starlette WebSocket, auth.guard (the same token checks as HTTP), live.hub, core.metrics
USED BY:    kitchen.live (KDS), orders.live (customer order status)

SECURITY:
  - the token is never in the URL (access logs, proxies, browser history); the first frame carries it.
  - an Origin header that is not one of the surface's CORS origins is refused BEFORE accept (cross-site WebSocket
    hijacking); a non-browser client without Origin is allowed (it still needs a token).
  - the token is re-checked every LIVE_REAUTH_S (revoked session, disabled account, new token_version -> 4001) and
    the socket closes when it expires (4001: the client refreshes, then reconnects).
  - nothing of the token or the frames is logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

import orjson
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from app.common.static_data.live import LiveClose, LiveMessage, LiveStream
from app.core.container import AppContainer
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import LIVE_CLOSES, LIVE_FRAMES
from app.core.surfaces import Surface
from app.live.hub import LiveConnection, LiveHub, TooManyConnectionsError
from app.modules.auth.guard import AccessTokenGuard
from app.modules.auth.principal import Principal

log = get_logger()


class LiveDeniedError(Exception):
    """The feed refuses this socket (close code + a short, safe reason)."""

    def __init__(self, code: LiveClose, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass
class Snapshot:
    """What the screen must show now, and the version of every aggregate in it (events not newer are stale)."""

    data: dict[str, Any]
    versions: dict[str, int] = field(default_factory=dict)


class LiveFeed(ABC):
    """
    PATTERN:      Strategy (one per stream) inside a Template Method (`serve_live` fixes the socket lifecycle).
    WHY:          Every live socket needs the SAME hard parts (auth handshake, Origin, re-auth, expiry, bounded buffer,
                  stale-version filter, resync, heartbeats, caps). Only "who may watch what" and "what is the
                  current state" differ per stream; a feed answers exactly those two questions.
    HOW TO EXTEND: subclass with `stream` + `surface`, implement authorize() (raise LiveDeniedError) and snapshot();
                  optionally frame_filter(). Add a relay rule that publishes the stream's events.
    USED BY:      kitchen.live.KitchenFeed, orders.live.OrderStatusFeed
    """

    stream: ClassVar[LiveStream]
    surface: ClassVar[Surface]

    def __init__(self, container: AppContainer, params: dict[str, str]) -> None:
        self.container = container
        self.params = params

    @abstractmethod
    async def authorize(self, principal: Principal) -> str:
        """The channel key this principal may watch (an outlet id, an order id), or raise LiveDeniedError."""

    @abstractmethod
    async def snapshot(self, key: str) -> Snapshot:
        """The current state from Postgres (the truth)."""

    def frame_filter(self) -> Any:
        """Optional per-socket filter for live frames (None = everything on the channel)."""
        return None


def _origin_allowed(websocket: WebSocket, container: AppContainer, surface: Surface) -> bool:
    origin = websocket.headers.get("origin")
    if origin is None:
        return True  # not a browser: the token is what authenticates it
    s = container.settings
    allowed = s.ADMIN_CORS_ORIGINS if surface is Surface.ADMIN else s.CUSTOMER_CORS_ORIGINS
    return origin in allowed


async def _close(websocket: WebSocket, stream: LiveStream, code: LiveClose, reason: str) -> None:
    LIVE_CLOSES.labels(stream=stream.value, reason=code.name.lower()).inc()
    if websocket.client_state is WebSocketState.CONNECTED:
        with contextlib.suppress(Exception):
            await websocket.send_bytes(orjson.dumps({"type": LiveMessage.BYE.value, "reason": reason}))
            await websocket.close(code=int(code), reason=reason)


async def _receive(websocket: WebSocket) -> str | bytes:
    """The next client frame (text or bytes); a disconnect raises WebSocketDisconnect."""
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    return message.get("text") or message.get("bytes") or b""


async def _authenticate(websocket: WebSocket, container: AppContainer, surface: Surface) -> tuple[Principal, str]:
    try:
        raw = await asyncio.wait_for(_receive(websocket), timeout=container.settings.LIVE_AUTH_TIMEOUT_S)
    except TimeoutError:
        raise LiveDeniedError(LiveClose.AUTH_TIMEOUT, "auth timeout") from None
    try:
        message = orjson.loads(raw)
        token = message["token"] if message.get("type") == LiveMessage.AUTH.value else None
    except (orjson.JSONDecodeError, TypeError, KeyError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise LiveDeniedError(LiveClose.BAD_REQUEST, "the first message must be an auth message")
    try:
        principal = await AccessTokenGuard(container).authenticate(token, surface, websocket.scope)
    except AppError:
        raise LiveDeniedError(LiveClose.UNAUTHORIZED, "unauthorized") from None
    return principal, token


async def serve_live(websocket: WebSocket, feed_class: type[LiveFeed]) -> None:
    """The template: see the module docstring. Returns when the socket is closed (by either side)."""
    container: AppContainer = websocket.state.container
    stream, surface = feed_class.stream, feed_class.surface
    hub: LiveHub | None = container.live
    if hub is None or not container.settings.LIVE_ENABLED:
        await websocket.close(code=int(LiveClose.TRY_AGAIN))
        return
    if not _origin_allowed(websocket, container, surface):
        LIVE_CLOSES.labels(stream=stream.value, reason="origin").inc()
        await websocket.close(code=int(LiveClose.FORBIDDEN))  # before accept: the handshake is refused (403)
        return
    await websocket.accept()
    feed = feed_class(container, dict(websocket.path_params) | dict(websocket.query_params))
    conn: LiveConnection | None = None
    try:
        principal, token = await _authenticate(websocket, container, surface)
        key = await feed.authorize(principal)
        conn = LiveConnection(stream, key, principal.subject_id, container.settings.LIVE_SEND_BUFFER)
        conn.filter = feed.frame_filter()
        hub.register(conn)
        await _run(websocket, container, hub, feed, conn, principal, token)
    except LiveDeniedError as exc:
        await _close(websocket, stream, exc.code, exc.reason)
    except TooManyConnectionsError:
        await _close(websocket, stream, LiveClose.TRY_AGAIN, "too many connections")
    except WebSocketDisconnect:
        pass
    finally:
        if conn is not None:
            hub.unregister(conn)


async def _send(websocket: WebSocket, frame: dict[str, Any] | bytes, stream: LiveStream) -> None:
    await websocket.send_bytes(frame if isinstance(frame, bytes) else orjson.dumps(frame))
    LIVE_FRAMES.labels(stream=stream.value, outcome="sent").inc()


async def _snapshot(websocket: WebSocket, feed: LiveFeed, conn: LiveConnection) -> None:
    snap = await feed.snapshot(conn.key)
    conn.seed(snap.versions)
    await _send(websocket, {"type": LiveMessage.SNAPSHOT.value, "stream": conn.stream.value, **snap.data}, conn.stream)


async def _run(
    websocket: WebSocket,
    container: AppContainer,
    hub: LiveHub,
    feed: LiveFeed,
    conn: LiveConnection,
    principal: Principal,
    token: str,
) -> None:
    settings = container.settings
    await _snapshot(websocket, feed, conn)

    async def sender() -> None:
        while True:
            frame = await conn.queue.get()
            await _send(websocket, frame, conn.stream)

    async def receiver() -> None:
        while True:  # clients may send pings / anything: ignored; a disconnect ends the session
            await _receive(websocket)

    async def ticker() -> LiveDeniedError | None:
        epoch, last_snapshot, last_ping, last_auth = hub.epoch, time.monotonic(), time.monotonic(), time.monotonic()
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            if conn.overflowed.is_set():
                return LiveDeniedError(LiveClose.TRY_AGAIN, "slow client")
            if time.time() >= principal.expires_at:
                return LiveDeniedError(LiveClose.SESSION_ENDED, "token expired")
            if now - last_auth >= settings.LIVE_REAUTH_S:
                last_auth = now
                try:
                    await AccessTokenGuard(container).authenticate(token, feed.surface, websocket.scope)
                except AppError:
                    return LiveDeniedError(LiveClose.SESSION_ENDED, "session ended")
            interval = settings.LIVE_RESYNC_S if hub.subscribed else settings.LIVE_DEGRADED_RESYNC_S
            if hub.epoch != epoch or now - last_snapshot >= interval:
                epoch, last_snapshot = hub.epoch, now
                await _snapshot(websocket, feed, conn)
            if now - last_ping >= settings.LIVE_PING_S:
                last_ping = now
                await _send(websocket, {"type": LiveMessage.PING.value}, conn.stream)

    tasks = [
        asyncio.create_task(sender(), name="live-send"),
        asyncio.create_task(receiver(), name="live-recv"),
        asyncio.create_task(ticker(), name="live-tick"),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    for task in done:
        if task.cancelled():
            continue
        exc = task.exception()
        if isinstance(exc, WebSocketDisconnect):
            return
        if exc is not None:
            log.warning("live.session_error", stream=conn.stream.value, error=type(exc).__name__)
            await _close(websocket, conn.stream, LiveClose.TRY_AGAIN, "server error")
            return
        result = task.result()
        if isinstance(result, LiveDeniedError):
            await _close(websocket, conn.stream, result.code, result.reason)
            return
