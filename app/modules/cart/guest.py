"""
PURPOSE:    Guest-cart tokens and the per-IP creation limits.
LAYER:      modules / cart
DEPENDS ON: secrets, hashlib, Redis (counters only; NEVER a queue), algorithms.lru_ttl (fallback counter)
USED BY:    modules.cart.service, modules.cart.router

SAFETY:
  - The token is 256 random bits from `secrets`, returned ONCE (creation response) and never stored: only its
    sha256 is (`carts.guest_token_hash`). It travels in the `X-Guest-Cart` header, never the query string (URLs end
    up in access logs, proxies and browser history).
  - Creation is limited per IP per minute AND per day. Redis down: the same limits from a bounded per-process
    fallback (like the coupon throttle), never "unlimited".
"""

from __future__ import annotations

import hashlib
import secrets

from redis.asyncio import Redis

from app.algorithms.lru_ttl import FixedWindowCounter
from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security.errors import TooManyRequestsError
from app.modules.auth.revocation import REDIS_ERRORS

log = get_logger()

GUEST_HEADER = "X-Guest-Cart"
TOKEN_BYTES = 32  # 256 bits

_FALLBACK_MINUTE = FixedWindowCounter(capacity=10_000, window_s=60)
_FALLBACK_DAY = FixedWindowCounter(capacity=10_000, window_s=86_400)


def new_guest_token() -> str:
    """A fresh guest token (URL-safe base64 of 256 random bits)."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_guest_token(token: str) -> str:
    """What is stored and looked up. A plain sha256 is enough: the input is 256 random bits (no dictionary)."""
    return hashlib.sha256(token.encode()).hexdigest()


class GuestCartThrottle:
    """Per-IP guest-cart creation limits: GUEST_CART_CREATE_PER_MINUTE and GUEST_CART_CREATE_PER_DAY."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings

    async def check_and_count(self, ip: str) -> None:
        """
        Count one creation for `ip`; raise 429 (+ Retry-After) past either limit.

        Raises:
            TooManyRequestsError: over the per-minute or per-day limit.
        """
        env = self.settings.ENV.value
        limits = (
            (infra_key(env, KeyPurpose.GUEST_CART_CREATES, "m", ip), 60, self.settings.GUEST_CART_CREATE_PER_MINUTE),
            (infra_key(env, KeyPurpose.GUEST_CART_CREATES, "d", ip), 86_400, self.settings.GUEST_CART_CREATE_PER_DAY),
        )
        try:
            pipe = self.redis.pipeline(transaction=True)
            for key, window, _ in limits:
                pipe.incr(key)
                pipe.expire(key, window, nx=True)
            counts = (await pipe.execute())[::2]
            for (key, _, limit), count in zip(limits, counts, strict=True):
                if int(count) > limit:
                    raise TooManyRequestsError(max(1, int(await self.redis.ttl(key))), "Too many guest carts.")
        except REDIS_ERRORS as exc:
            log.warning("guest_cart.throttle_fallback", error=type(exc).__name__)
            for (key, _, limit), counter in zip(limits, (_FALLBACK_MINUTE, _FALLBACK_DAY), strict=True):
                if counter.incr(key) > limit:
                    raise TooManyRequestsError(max(1, int(counter.ttl(key))), "Too many guest carts.") from exc
