"""Health probes: liveness ignores dependencies; readiness returns 503 when Redis is down."""

from __future__ import annotations

import fakeredis
import httpx


async def test_live(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["data"] == {"status": "alive"}


async def test_ready_when_all_up(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/ready")
    body = resp.json()
    assert resp.status_code == 200
    assert body["success"] is True
    assert body["data"]["database"]["status"] == "up"
    assert body["data"]["redis"]["status"] == "up"
    assert body["data"]["kafka"]["status"] == "not_configured"


async def test_ready_503_when_redis_down(client: httpx.AsyncClient, redis_server: fakeredis.FakeServer) -> None:
    redis_server.connected = False
    resp = await client.get("/health/ready")
    body = resp.json()
    assert resp.status_code == 503
    assert body["success"] is False
    assert body["data"]["redis"] == {"status": "down", "error": "ConnectionError"}
    assert body["data"]["database"]["status"] == "up"
    assert body["errors"][0] == {"code": "SERVICE_UNAVAILABLE", "field": "redis", "detail": "redis is down"}
    # Liveness must stay green: restarting the pod would not fix Redis.
    assert (await client.get("/health/live")).status_code == 200
