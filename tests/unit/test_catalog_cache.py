"""CachedProductRepository (Proxy): hit/miss, single flight under a stampede, negative caching, TTL jitter,
fail-open when Redis is down, and version-bump invalidation through the EventBus observer."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import fakeredis
import pytest

from app.common.events.bus import EventBus
from app.modules.catalog.cache import CachedProductRepository, CatalogCacheInvalidator
from app.modules.catalog.events import CatalogChanged
from app.modules.catalog.read_repository import ProductQuery
from tests.conftest import make_settings

OUTLET = uuid.uuid4()


class FakeInner:
    """Stands in for ProductReadRepository; counts loads and can be slow."""

    def __init__(self, delay: float = 0.0) -> None:
        self.calls = 0
        self.delay = delay
        self.price = 19900

    async def list_products(self, outlet_id: uuid.UUID, query: ProductQuery) -> dict[str, Any] | None:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return {"items": [{"price": self.price}], "q": query.q}

    async def product_detail(self, outlet_id: uuid.UUID, ref: str) -> dict[str, Any] | None:
        self.calls += 1
        return None  # not visible

    async def menu(self, outlet_id: uuid.UUID, root: uuid.UUID | None, include: bool) -> dict[str, Any] | None:
        self.calls += 1
        return {"categories": []}


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


def _proxy(server: fakeredis.FakeServer, inner: FakeInner) -> CachedProductRepository:
    return CachedProductRepository(inner, fakeredis.FakeAsyncRedis(server=server), make_settings())  # type: ignore[arg-type]


async def test_miss_then_hit(server: fakeredis.FakeServer) -> None:
    inner = FakeInner()
    proxy = _proxy(server, inner)
    first = await proxy.list_products(OUTLET, ProductQuery())
    assert proxy.last_result == "miss"
    second = await proxy.list_products(OUTLET, ProductQuery())
    assert proxy.last_result == "hit" and first == second and inner.calls == 1
    await proxy.list_products(OUTLET, ProductQuery(q="biryani"))  # different params -> different key
    assert inner.calls == 2


async def test_single_flight_under_stampede(server: fakeredis.FakeServer) -> None:
    inner = FakeInner(delay=0.1)
    proxies = [_proxy(server, inner) for _ in range(20)]  # 20 concurrent requests, cold key
    results = await asyncio.gather(*(p.list_products(OUTLET, ProductQuery()) for p in proxies))
    assert inner.calls == 1  # one rebuild; the others waited for it
    assert all(r == results[0] for r in results)
    assert sorted(p.last_result or "" for p in proxies).count("hit") == 19


async def test_negative_caching(server: fakeredis.FakeServer) -> None:
    inner = FakeInner()
    proxy = _proxy(server, inner)
    assert await proxy.product_detail(OUTLET, "ghost") is None
    assert await proxy.product_detail(OUTLET, "ghost") is None
    assert inner.calls == 1 and proxy.last_result == "hit"
    redis = fakeredis.FakeAsyncRedis(server=server)
    ttls = [await redis.ttl(k) for k in await redis.keys("*:catalog:detail:*")]
    assert ttls and all(0 < t <= 30 for t in ttls)


async def test_ttl_jitter(server: fakeredis.FakeServer) -> None:
    inner = FakeInner()
    for i in range(30):
        await _proxy(server, inner).list_products(OUTLET, ProductQuery(q=f"q{i}"))
    redis = fakeredis.FakeAsyncRedis(server=server)
    ttls = {await redis.ttl(k) for k in await redis.keys("*:catalog:list:*")}
    assert all(270 <= t <= 330 for t in ttls) and len(ttls) > 3  # 300 s +-10 %, not all equal


async def test_fail_open_when_redis_down(server: fakeredis.FakeServer) -> None:
    inner = FakeInner()
    proxy = _proxy(server, inner)
    server.connected = False
    assert await proxy.list_products(OUTLET, ProductQuery()) == {"items": [{"price": 19900}], "q": None}
    assert proxy.last_result == "error" and inner.calls == 1


async def test_version_bump_invalidates_global_and_outlet(server: fakeredis.FakeServer) -> None:
    inner = FakeInner()
    settings = make_settings()
    bus = EventBus()
    bus.subscribe(CatalogChanged, CatalogCacheInvalidator(fakeredis.FakeAsyncRedis(server=server), settings))
    other = uuid.uuid4()
    await _proxy(server, inner).list_products(OUTLET, ProductQuery())
    await _proxy(server, inner).list_products(other, ProductQuery())
    assert inner.calls == 2

    inner.price = 18900
    assert await bus.publish(CatalogChanged(outlet_id=OUTLET, reason="override")) == 1
    mine = _proxy(server, inner)
    assert (await mine.list_products(OUTLET, ProductQuery()))["items"][0]["price"] == 18900  # type: ignore[index]
    theirs = _proxy(server, inner)
    await theirs.list_products(other, ProductQuery())
    assert (mine.last_result, theirs.last_result) == ("miss", "hit")  # only the changed outlet was invalidated

    await bus.publish(CatalogChanged(outlet_id=None, reason="product.update"))
    again = _proxy(server, inner)
    await again.list_products(other, ProductQuery())
    assert again.last_result == "miss"  # global bump reaches every outlet
