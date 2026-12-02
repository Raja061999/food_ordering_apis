"""PermissionCacheProxy: 1 Redis call per hit, versioned invalidation (no stale fill), fallback, fail closed."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import pytest
from structlog.testing import capture_logs

from app.core.exceptions import ServiceUnavailableError
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.effective import EffectivePermissions
from tests.conftest import make_settings

ADMIN = uuid.UUID("01a0fa7c-0000-7000-8000-000000000001")


class SpyRedis(fakeredis.FakeAsyncRedis):
    """Counts commands sent to Redis."""

    calls: list[str]

    async def execute_command(self, *args: Any, **options: Any) -> Any:
        self.calls.append(str(args[0]))
        return await super().execute_command(*args, **options)  # type: ignore[no-untyped-call]


def _proxy(redis: Any, loads: list[int], rows: list[Any] | None = None, fail: bool = False) -> PermissionCacheProxy:
    @asynccontextmanager
    async def session_factory() -> AsyncIterator[Any]:
        yield None  # never used: _load (the DB access) is replaced below

    proxy = PermissionCacheProxy(redis, make_settings(), session_factory)  # type: ignore[arg-type]

    async def load(admin_id: uuid.UUID) -> Any:
        loads.append(1)
        if fail:
            raise ServiceUnavailableError()
        return EffectivePermissions.from_rows(str(admin_id), rows or [("grant", "order:read", None, "X")])

    proxy._load = load  # type: ignore[method-assign]
    return proxy


async def test_hit_is_exactly_one_redis_call_and_zero_loads() -> None:
    redis = SpyRedis()
    redis.calls = []
    loads: list[int] = []
    proxy = _proxy(redis, loads)
    await proxy.get(ADMIN)  # miss: MGET + SET, one load
    redis.calls.clear()
    effective = await proxy.get(ADMIN)
    assert redis.calls == ["MGET"] and len(loads) == 1
    assert effective.allows("order:read")


async def test_invalidation_forces_reload() -> None:
    redis = fakeredis.FakeAsyncRedis()
    loads: list[int] = []
    proxy = _proxy(redis, loads)
    await proxy.get(ADMIN)
    await proxy.invalidate_user(ADMIN)
    await proxy.get(ADMIN)
    await proxy.invalidate_all()
    await proxy.get(ADMIN)
    assert len(loads) == 3


async def test_stale_fill_after_invalidation_is_never_served() -> None:
    # Request R reads versions, then (slowly) loads from Postgres; meanwhile an admin revokes and invalidates.
    redis = fakeredis.FakeAsyncRedis()
    loads: list[int] = []
    proxy = _proxy(redis, loads, rows=[("grant", "order:read", None, "X")])
    original = proxy._load

    async def slow_load(admin_id: uuid.UUID) -> Any:
        result = await original(admin_id)
        await proxy.invalidate_user(admin_id)  # the revoke lands while R is still loading
        return result

    proxy._load = slow_load  # type: ignore[method-assign]
    await proxy.get(ADMIN)  # R writes its (now stale) payload, stamped with the OLD user version
    proxy._load = original  # type: ignore[method-assign]
    await proxy.get(ADMIN)
    assert len(loads) == 2  # the stale payload did not match the new version -> reloaded


async def test_redis_down_falls_back_with_warning() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    loads: list[int] = []
    proxy = _proxy(fakeredis.FakeAsyncRedis(server=server), loads)
    with capture_logs() as logs:
        effective = await proxy.get(ADMIN)
    assert effective.allows("order:read") and len(loads) == 1
    assert [e["log_level"] for e in logs if e["event"] == "rbac.permission_cache_unavailable"] == ["warning"]


async def test_postgres_down_is_503_never_allow() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    proxy = _proxy(fakeredis.FakeAsyncRedis(server=server), [], fail=True)
    with pytest.raises(ServiceUnavailableError):
        await proxy.get(ADMIN)
