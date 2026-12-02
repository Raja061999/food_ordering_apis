"""
PURPOSE:    Shared setup for the 7b live-stream tests: serve a started test app with a REAL server (uvicorn, on a free
            port, lifespan off: the app is already started) and talk to it with a real WebSocket client; deliver
            foodapp.kot.events.v1 / orders.events.v1 outbox rows to the REAL LiveRelayConsumer (no broker), which
            publishes on the test's shared fakeredis server.
LAYER:      tests
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import orjson
import uvicorn
import websockets
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.kafka_topics import Topic
from app.core.db import build_session_factory
from app.live.relay import LiveRelayConsumer
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from tests.conftest import ADMIN_ORIGIN, DbApp, make_settings
from tests.integration.payment_support import NoPublisher

KITCHEN_WS = "/api/v1/admin/outlets/{outlet}/kitchen/stream"
ORDER_WS = "/api/v1/customer/orders/{order}/stream"
FLEET_WS = "/api/v1/admin/outlets/{outlet}/riders/stream"  # 9b-2
DELIVERY_WS = "/api/v1/customer/orders/{order}/delivery/stream"  # 9b-2
RIDER_WS = "/api/v1/admin/rider/stream"  # 9b-2


@asynccontextmanager
async def serve(app: DbApp) -> AsyncIterator[str]:
    """`ws://127.0.0.1:<port>` of a real uvicorn serving this (already started) app."""
    config = uvicorn.Config(
        app.asgi, host="127.0.0.1", port=0, lifespan="off", log_level="warning", ws="websockets-sansio"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)


def bearer(headers: dict[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


@asynccontextmanager
async def socket(
    base: str, path: str, token: str | None, *, origin: str | None = ADMIN_ORIGIN, first: Any = None
) -> AsyncIterator[Any]:
    """A connected client that has sent its auth message (or `first` instead, or nothing when token is None)."""
    headers = {"Origin": origin} if origin else {}
    async with websockets.connect(base + path, additional_headers=headers, open_timeout=5) as ws:
        if first is not None:
            await ws.send(first if isinstance(first, str) else orjson.dumps(first).decode())
        elif token is not None:
            await ws.send(orjson.dumps({"type": "auth", "token": token}).decode())
        yield ws


async def frame(ws: Any, kind: str | None = None, *, within: float = 5.0, skip: Sequence[str] = ("ping",)) -> Any:
    """The next frame (of `kind`), skipping pings."""
    async with asyncio.timeout(within):
        while True:
            data = orjson.loads(await ws.recv())
            if data.get("type") in skip and data.get("type") != kind:
                continue
            if kind is None or data.get("type") == kind:
                return data


async def quiet(ws: Any, kind: str = "event", within: float = 1.0) -> bool:
    """True when no frame of `kind` arrives within `within` seconds (pings / snapshots ignored)."""
    try:
        await frame(ws, kind, within=within, skip=("ping", "snapshot"))
    except TimeoutError:
        return True
    return False


async def closed_with(ws: Any, within: float = 5.0) -> int:
    """Read until the server closes; the close code."""
    try:
        async with asyncio.timeout(within):
            while True:
                await ws.recv()
    except websockets.ConnectionClosed as exc:
        return int(exc.rcvd.code) if exc.rcvd else -1
    return -1


# ---------------------------------------------------------------- the relay without a broker
@asynccontextmanager
async def relay(app: DbApp) -> AsyncIterator[LiveRelayConsumer]:
    yield LiveRelayConsumer(
        make_settings(DATABASE_URL=app.db.app_url),
        NoPublisher(),
        redis=fakeredis.FakeAsyncRedis(server=app.redis_server),
    )


async def relay_pending(app: DbApp, consumer: LiveRelayConsumer, *, mark: bool = True) -> list[Outcome]:
    """Deliver every unpublished kot / order / delivery event (commit order) to the relay; mark them published."""
    engine = create_async_engine(app.db.app_url)
    factory = build_session_factory(engine)
    outcomes: list[Outcome] = []
    try:
        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(OutboxEvent)
                        .where(
                            OutboxEvent.topic.in_(
                                [Topic.KOT_EVENTS.value, Topic.ORDERS_EVENTS.value, Topic.DELIVERY_EVENTS.value]
                            ),
                            OutboxEvent.published_at.is_(None),
                        )
                        .order_by(OutboxEvent.seq)
                    )
                ).all()
            )
        for row in rows:
            record = InboundRecord(
                topic=row.topic, partition=0, offset=row.seq, key=row.aggregate_id.encode(), value=None, headers=[]
            )
            outcomes.append(await consumer.consume(to_envelope(row, "test"), record))
        if mark and rows:
            async with factory() as session, session.begin():
                await session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id.in_([r.id for r in rows]))
                    .values(published_at=OutboxEvent.created_at)
                )
    finally:
        await engine.dispose()
    return outcomes
