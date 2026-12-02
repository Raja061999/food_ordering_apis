"""
PURPOSE:    Cache of the PUBLIC "coupons available at outlet X" list (version-bump invalidation), and the CouponsChanged
            observer that invalidates it.
LAYER:      modules / coupons (infrastructure)
DEPENDS ON: Redis (cache only; NEVER a queue), core.metrics
USED BY:    modules.coupons.router_customer (reads), app.main lifespan (observer registration)

Keys ({env} = settings.ENV):
  {env}:coupons:v                       version (INCR on every coupon admin write)
  {env}:coupons:list:{outlet}:v{N}      cached JSON list (TTL COUPON_LIST_CACHE_TTL_S)
RULE: only definitions are cached (what a coupon IS). Usage counters, allowlists and per-customer eligibility are
      never cached: validate / reserve always read them from Postgres.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import orjson
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.context import get_request_context
from app.core.logging import get_logger
from app.core.metrics import CACHE_REQUESTS
from app.modules.coupons.events import CouponsChanged

log = get_logger()


def version_key(settings: Settings) -> str:
    return f"{settings.ENV.value}:coupons:v"


def _count(result: str) -> None:
    CACHE_REQUESTS.labels(cache="coupons", op="list", result=result).inc()
    ctx = get_request_context()
    if ctx is not None:
        if result == "hit":
            ctx.cache_hits += 1
        elif result == "miss":
            ctx.cache_misses += 1


class CachedCouponList:
    """
    PATTERN: Proxy (caching proxy) in front of the "available coupons" loader.

    WHY: the coupon strip on the outlet page is requested on every menu view, but definitions change a few times a
        day. One Redis GET replaces 1 query; admin writes bump a version so no stale definition outlives a commit.

    HOW TO EXTEND: cache another definition-only read with the same version key (anything usage- or customer-specific
        must stay uncached).

    USED BY: router_customer.list_outlet_coupons.
    """

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings
        self.last_result: str | None = None

    async def get(
        self, outlet_id: uuid.UUID, loader: Callable[[], Awaitable[list[dict[str, Any]]]]
    ) -> list[dict[str, Any]]:
        try:
            version = int(await self.redis.get(version_key(self.settings)) or 0)
            key = f"{self.settings.ENV.value}:coupons:list:{outlet_id}:v{version}"
            raw = await self.redis.get(key)
        except RedisError as exc:
            log.warning("coupon_cache.unavailable", error=type(exc).__name__)
            _count("error")
            self.last_result = "error"
            return await loader()
        if raw is not None:
            _count("hit")
            self.last_result = "hit"
            now = datetime.now(UTC)
            # An entry may outlive a coupon's valid_to by < TTL: drop those on read.
            return [c for c in orjson.loads(raw) if datetime.fromisoformat(c["valid_to"]) > now]
        _count("miss")
        self.last_result = "miss"
        value = await loader()
        try:
            await self.redis.set(key, orjson.dumps(value), ex=self.settings.COUPON_LIST_CACHE_TTL_S)
        except RedisError as exc:
            log.warning("coupon_cache.write_failed", error=type(exc).__name__)
        return value


class CouponListInvalidator:
    """Observer of CouponsChanged (after COMMIT): INCR the version so every cached list is unreachable."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    async def __call__(self, event: CouponsChanged) -> None:
        try:
            version = await self.redis.incr(version_key(self.settings))
        except RedisError as exc:
            # Bounded staleness: entries expire within COUPON_LIST_CACHE_TTL_S; validate never uses the cache.
            log.error("coupon_cache.invalidation_failed", error=type(exc).__name__)
            return
        log.info("coupon_cache.invalidated", coupon_id=str(event.coupon_id), reason=event.reason, version=version)
