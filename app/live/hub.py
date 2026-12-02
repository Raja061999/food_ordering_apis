"""
PURPOSE:    LiveHub: this API process's ONE Redis pattern subscription for the live streams, and the sockets it feeds.
            An event published on `food:{env}:live:{stream}:{key}` reaches every socket registered for (stream, key)
            in every API process (fan-out across workers, SPEC 1C).
LAYER:      live (infrastructure)
DEPENDS ON: redis.asyncio (pub/sub), core.metrics, static_data (cache_keys, live)
USED BY:    app.main (lifespan start / stop), live.session (register / unregister), live.relay (publish), tests

RULES:
  - Redis carries live events ONLY: fire-and-forget, never a queue. A frame nobody receives is gone; the session's
    periodic snapshot (and the one after a reconnect / a resubscribe) is what makes the screen correct.
  - Per socket: a BOUNDED buffer. A slow client overflows it and is closed (1013, it reconnects with a snapshot);
    it never grows memory or delays other sockets.
  - Per socket: the last version seen per aggregate (KOT / order). An older or equal version is dropped (stale
    or duplicate: the relay is at-least-once and pub/sub has no order guarantee across a reconnect).
SCALING: every process receives every live event (one PSUBSCRIBE) and filters locally. Kitchen + order status events
         are a few hundred per second at peak; past that, subscribe per channel or use sharded pub/sub (ADR 0030).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from typing import Any

import orjson
from redis.asyncio import Redis

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.live import LiveMessage, LiveStream
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import LIVE_CONNECTIONS, LIVE_FRAMES, LIVE_HUB_UP

log = get_logger()


def channel(settings: Settings, stream: LiveStream, key: str) -> str:
    return infra_key(settings.ENV.value, KeyPurpose.LIVE, stream.value, key)


async def publish(redis: Redis, settings: Settings, stream: LiveStream, key: str, frame: dict[str, Any]) -> int:
    """Fire-and-forget publish (the relay). Returns how many PROCESSES received it (0 = nobody listening)."""
    return int(await redis.publish(channel(settings, stream, key), orjson.dumps(frame)))


class TooManyConnectionsError(Exception):
    """This process or this user is at its live-socket cap: the client should retry later (1013)."""


@dataclass(eq=False)
class LiveConnection:
    """One socket's mailbox: bounded frames + the last version per aggregate."""

    stream: LiveStream
    key: str
    subject_id: uuid.UUID
    buffer: int
    queue: asyncio.Queue[dict[str, Any] | bytes] = field(init=False)  # bytes = the frame as published (9b-2)
    versions: dict[str, int] = field(default_factory=dict)
    overflowed: asyncio.Event = field(default_factory=asyncio.Event)
    filter: Any = None  # optional callable(frame) -> bool (e.g. one station of the kitchen)

    def __post_init__(self) -> None:
        self.queue = asyncio.Queue(maxsize=self.buffer)

    def seed(self, versions: dict[str, int]) -> None:
        """After a snapshot: what the screen now shows (older events in flight are stale)."""
        self.versions.update(versions)

    def offer(self, frame: dict[str, Any], raw: bytes | None = None) -> bool:
        """Queue a frame unless stale / filtered; overflow marks the socket for closing. True = queued.
        `raw` (9b-2): the frame's bytes as published; queued instead of the dict so N sockets of one channel share
        ONE serialization (the map: ~1 frame per rider per 3 s to every dispatcher screen)."""
        if self.filter is not None and not self.filter(frame):
            return False
        aggregate, version = frame.get("aggregate_id"), frame.get("version")
        if aggregate is not None and isinstance(version, int):
            if self.versions.get(aggregate, 0) >= version:
                LIVE_FRAMES.labels(stream=self.stream.value, outcome="stale").inc()
                return False
            self.versions[aggregate] = version
        try:
            self.queue.put_nowait(raw if raw is not None else frame)
        except asyncio.QueueFull:
            self.overflowed.set()
            LIVE_FRAMES.labels(stream=self.stream.value, outcome="slow_client").inc()
            return False
        return True


class LiveHub:
    """
    PATTERN:      Observer (publish / subscribe across processes).
    WHY:          A kitchen screen on API process A must see a ticket a chef started through process B. Each process
                  keeps its own sockets and ONE subscription; publishers (the relay) never know who listens, and a
                  process with no sockets for an outlet simply ignores its events.
    HOW TO EXTEND: a new stream = a LiveStream member, a relay rule that publishes on its channel, and a LiveFeed
                  (live.session) that authorizes a socket and builds its snapshot. The hub needs no change.
    USED BY:      live.session (sockets), live.relay (publish), the API lifespan
    """

    def __init__(self, settings: Settings, redis: Redis) -> None:
        self.settings = settings
        self.redis = redis
        self._by_key: dict[tuple[LiveStream, str], set[LiveConnection]] = {}
        self._per_subject: dict[uuid.UUID, int] = {}
        self._task: asyncio.Task[None] | None = None
        self.subscribed = False
        self.epoch = 0  # +1 at every (re)subscription: sessions resync after a gap
        self.pattern = infra_key(settings.ENV.value, KeyPurpose.LIVE, "*")
        self._prefix = infra_key(settings.ENV.value, KeyPurpose.LIVE, "")

    # ------------------------------------------------------------ sockets
    @property
    def connections(self) -> int:
        return sum(len(c) for c in self._by_key.values())

    def register(self, conn: LiveConnection) -> None:
        if self.connections >= self.settings.LIVE_MAX_CONNECTIONS:
            raise TooManyConnectionsError("process")
        if self._per_subject.get(conn.subject_id, 0) >= self.settings.LIVE_MAX_PER_SUBJECT:
            raise TooManyConnectionsError("subject")
        self._by_key.setdefault((conn.stream, conn.key), set()).add(conn)
        self._per_subject[conn.subject_id] = self._per_subject.get(conn.subject_id, 0) + 1
        LIVE_CONNECTIONS.labels(stream=conn.stream.value).inc()

    def unregister(self, conn: LiveConnection) -> None:
        group = self._by_key.get((conn.stream, conn.key))
        if group is None or conn not in group:
            return
        group.discard(conn)
        if not group:
            del self._by_key[(conn.stream, conn.key)]
        left = self._per_subject.get(conn.subject_id, 1) - 1
        if left <= 0:
            self._per_subject.pop(conn.subject_id, None)
        else:
            self._per_subject[conn.subject_id] = left
        LIVE_CONNECTIONS.labels(stream=conn.stream.value).dec()

    def dispatch(self, stream: LiveStream, key: str, frame: dict[str, Any], raw: bytes | None = None) -> int:
        """Hand a frame to every local socket of (stream, key) (`raw`: its published bytes, sent as they are).
        Returns how many queued it."""
        group = self._by_key.get((stream, key))
        if not group:
            LIVE_FRAMES.labels(stream=stream.value, outcome="dropped_no_socket").inc()
            return 0
        return sum(conn.offer(frame, raw) for conn in list(group))

    def broadcast_degraded(self) -> None:
        for group in list(self._by_key.values()):
            for conn in list(group):
                with contextlib.suppress(asyncio.QueueFull):
                    conn.queue.put_nowait({"type": LiveMessage.DEGRADED.value})

    # ------------------------------------------------------------ the subscription
    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="live-hub")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        self._set_subscribed(False)

    def _set_subscribed(self, up: bool) -> None:
        if self.subscribed and not up:
            self.broadcast_degraded()
        self.subscribed = up
        LIVE_HUB_UP.set(1 if up else 0)

    async def _loop(self) -> None:
        backoff = 0.5
        while True:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.psubscribe(self.pattern)
                self.epoch += 1
                self._set_subscribed(True)
                log.info("live.hub_subscribed", epoch=self.epoch)
                backoff = 0.5
                try:
                    while True:
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if message is not None:
                            self._on_message(message)
                finally:
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()  # type: ignore[no-untyped-call]  # redis-py stub gap
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect with backoff; sessions resync from Postgres meanwhile
                self._set_subscribed(False)
                log.warning("live.hub_down", error=type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)

    def _on_message(self, message: dict[str, Any]) -> None:
        raw_channel = message.get("channel")
        name = raw_channel.decode() if isinstance(raw_channel, bytes) else str(raw_channel)
        stream_name, _, key = name.removeprefix(self._prefix).partition(":")
        try:
            stream = LiveStream(stream_name)
            raw = message["data"]
            frame = orjson.loads(raw)
        except (ValueError, orjson.JSONDecodeError):
            log.warning("live.bad_frame", channel=name[:80])
            return
        if isinstance(frame, dict):
            self.dispatch(stream, key, frame, raw if isinstance(raw, bytes) else None)
