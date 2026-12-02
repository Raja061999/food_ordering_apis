"""
PURPOSE:    CachedProductRepository (Proxy over ProductReadRepository) for customer catalog reads, and the
            CatalogChanged observer that invalidates it by bumping version numbers.
LAYER:      modules / catalog (infrastructure)
DEPENDS ON: Redis (cache only; NEVER a queue), core.metrics, core.context, modules.catalog.read_repository
USED BY:    modules.catalog.router_customer (reads), modules.catalog.listeners (invalidation)

Keys ({env} = settings.ENV):
  {env}:catalog:v:global            global catalog version (categories / products / variants / combos)
  {env}:catalog:v:outlet:{outlet}   per-outlet version (overrides, outlet status/open)
  {env}:catalog:{op}:{outlet}:g{G}:o{O}:{param-hash}       cached JSON (TTL CATALOG_CACHE_TTL_S +-10%)
  ...:lock                          single-flight lock (SET NX PX)
Invalidation = INCR a version: every older key becomes unreachable at once (no SCAN/DEL storms) and expires by TTL.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import orjson
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.context import get_request_context
from app.core.logging import get_logger
from app.core.metrics import CACHE_REQUESTS, CATALOG_CACHE_INVALIDATION_FAILURES
from app.modules.catalog.events import CatalogChanged
from app.modules.catalog.read_repository import ProductQuery, ProductReadRepository

log = get_logger()

# One round trip: read both versions, build the data key, GET it. Returns {global_v, outlet_v, value|nil}.
# NOTE: builds a key inside Lua (fine on a single Redis; on Redis Cluster use a hash tag per outlet).
_VERSIONED_GET = """
local gv = redis.call('GET', KEYS[1]) or '0'
local ov = redis.call('GET', KEYS[2]) or '0'
local key = ARGV[1] .. ':g' .. gv .. ':o' .. ov .. ':' .. ARGV[2]
return {gv, ov, redis.call('GET', key)}
"""
# Release the single-flight lock only if we still own it.
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""
_NONE = b"null"  # negative-cache marker ("this outlet/product is not visible")
LOCK_TTL_MS = 5000
WAIT_STEP_S = 0.025
WAIT_STEPS = 12  # ~300 ms waiting for the lock holder before loading ourselves


def global_version_key(settings: Settings) -> str:
    return f"{settings.ENV.value}:catalog:v:global"


def outlet_version_key(settings: Settings, outlet_id: uuid.UUID | str) -> str:
    return f"{settings.ENV.value}:catalog:v:outlet:{outlet_id}"


class SingleFlight:
    """
    The stampede guard (SPEC 2.6) shared by the catalog cache and the menu overlay cache (8c-3b): the first reader of a
    missing key OWNS the rebuild (SET NX PX + a unique token); the others poll the key briefly (WAIT_STEPS x
    WAIT_STEP_S) and use the owner's value, then load themselves. Release is token-checked (Lua). Redis errors
    propagate: each cache decides how to fail open.
    """

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def own_or_wait(self, key: str) -> tuple[str | None, bytes | str | None]:
        """(token, None) = we own the rebuild; (None, raw) = the owner stored it meanwhile; (None, None) = load."""
        token = secrets.token_hex(8)
        if await self.redis.set(f"{key}:lock", token, nx=True, px=LOCK_TTL_MS):
            return token, None
        for _ in range(WAIT_STEPS):
            await asyncio.sleep(WAIT_STEP_S)
            raw = await self.redis.get(key)
            if raw is not None:
                return None, raw
        return None, None

    async def release(self, key: str, token: str) -> None:
        await self.redis.eval(_RELEASE, 1, f"{key}:lock", token)


def _count(op: str, result: str) -> None:
    CACHE_REQUESTS.labels(cache="catalog", op=op, result=result).inc()
    ctx = get_request_context()
    if ctx is not None:
        if result == "hit":
            ctx.cache_hits += 1
        elif result == "miss":
            ctx.cache_misses += 1


class CachedProductRepository:
    """
    PATTERN: Proxy (caching proxy). Same methods as ProductReadRepository; callers cannot tell them apart.

    WHY: the customer menu/list is the hottest read in the system and changes rarely. Cache-aside in front of the
        real repository turns ~3 SQL queries into 1 Redis round trip, while the real repository stays simple and
        testable without Redis. Hardening against the classic cache failures:
          - stampede: single-flight lock (SET NX) so one request rebuilds a hot key while others briefly wait
          - synchronized expiry: TTL +-10% jitter
          - probing of missing ids: negative caching (CATALOG_CACHE_NEGATIVE_TTL_S)
          - staleness: version-bump invalidation from admin writes (EventBus observer, after commit)
          - Redis down: fail open to Postgres (counted as result="error")

    HOW TO EXTEND: add a method that calls `self._cached(op, outlet_id, params, loader)`; if the new data depends on
        something else that changes, publish CatalogChanged for it (or a new version key).

    USED BY: modules.catalog.router_customer.
    """

    def __init__(self, inner: ProductReadRepository, redis: Redis, settings: Settings) -> None:
        self.inner = inner
        self.redis = redis
        self.settings = settings
        self.last_result: str | None = None  # "hit" | "miss" | "error" (X-Cache header)

    async def list_products(self, outlet_id: uuid.UUID, query: ProductQuery) -> dict[str, Any] | None:
        return await self._cached(
            "list", outlet_id, query.cache_fields(), lambda: self.inner.list_products(outlet_id, query)
        )

    async def product_detail(self, outlet_id: uuid.UUID, ref: str) -> dict[str, Any] | None:
        return await self._cached("detail", outlet_id, {"r": ref}, lambda: self.inner.product_detail(outlet_id, ref))

    async def menu(
        self, outlet_id: uuid.UUID, root_id: uuid.UUID | None, include_products: bool
    ) -> dict[str, Any] | None:
        return await self._cached(
            "menu",
            outlet_id,
            {"c": str(root_id) if root_id else None, "p": include_products},
            lambda: self.inner.menu(outlet_id, root_id, include_products),
        )

    # ------------------------------------------------------------ cache-aside core
    async def _cached(
        self,
        op: str,
        outlet_id: uuid.UUID,
        params: dict[str, Any],
        loader: Callable[[], Awaitable[dict[str, Any] | None]],
    ) -> dict[str, Any] | None:
        prefix = f"{self.settings.ENV.value}:catalog:{op}:{outlet_id}"
        digest = hashlib.sha256(orjson.dumps(params, option=orjson.OPT_SORT_KEYS)).hexdigest()[:24]
        try:
            gv, ov, raw = await self.redis.eval(
                _VERSIONED_GET,
                2,
                global_version_key(self.settings),
                outlet_version_key(self.settings, outlet_id),
                prefix,
                digest,
            )
        except RedisError as exc:
            return await self._fail_open(op, loader, exc)
        if raw is not None:
            return self._hit(op, raw)
        key = f"{prefix}:g{_s(gv)}:o{_s(ov)}:{digest}"

        # STEP: single flight. The lock holder loads + stores; others poll briefly, then load themselves.
        flight = SingleFlight(self.redis)
        try:
            token, raw = await flight.own_or_wait(key)
        except RedisError as exc:
            return await self._fail_open(op, loader, exc)
        if raw is not None:
            return self._hit(op, raw)

        _count(op, "miss")
        self.last_result = "miss"
        try:
            value = await loader()
        finally:
            if token is not None:
                await self._quiet(flight.release(key, token))
        await self._quiet(self._store(key, value))
        return value

    async def _store(self, key: str, value: dict[str, Any] | None) -> None:
        if value is None:
            await self.redis.set(key, _NONE, ex=self.settings.CATALOG_CACHE_NEGATIVE_TTL_S)
            return
        base = self.settings.CATALOG_CACHE_TTL_S
        jitter = secrets.randbelow(max(1, base // 5) + 1) - base // 10  # +-10%
        await self.redis.set(key, orjson.dumps(value), ex=max(1, base + jitter))

    def _hit(self, op: str, raw: bytes | str) -> dict[str, Any] | None:
        _count(op, "hit")
        self.last_result = "hit"
        data = raw.encode() if isinstance(raw, str) else raw
        return None if data == _NONE else orjson.loads(data)

    async def _fail_open(
        self, op: str, loader: Callable[[], Awaitable[dict[str, Any] | None]], exc: Exception
    ) -> dict[str, Any] | None:
        log.warning("catalog_cache.unavailable", op=op, error=type(exc).__name__)
        _count(op, "error")
        self.last_result = "error"
        return await loader()

    @staticmethod
    async def _quiet(awaitable: Awaitable[Any]) -> None:
        try:
            await awaitable
        except RedisError as exc:
            log.warning("catalog_cache.write_failed", error=type(exc).__name__)


def _s(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class CatalogCacheInvalidator:
    """
    Observer of CatalogChanged: INCR the global or the outlet version so every cached entry built from the old
    data becomes unreachable. Runs after COMMIT (published from uow.after_commit), so a rolled-back write never
    invalidates and a reader can never re-cache pre-commit data under the new version.
    """

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    async def __call__(self, event: CatalogChanged) -> None:
        scope = "global" if event.outlet_id is None else "outlet"
        key = (
            global_version_key(self.settings)
            if event.outlet_id is None
            else outlet_version_key(self.settings, event.outlet_id)
        )
        try:
            version = await self.redis.incr(key)
        except RedisError as exc:
            # Bounded staleness: entries expire within CATALOG_CACHE_TTL_S anyway.
            CATALOG_CACHE_INVALIDATION_FAILURES.labels(scope=scope).inc()
            log.error("catalog_cache.invalidation_failed", scope=scope, error=type(exc).__name__)
            return
        log.info(
            "catalog_cache.invalidated",
            scope=scope,
            outlet_id=str(event.outlet_id or ""),
            reason=event.reason,
            version=version,
        )
