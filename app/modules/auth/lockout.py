"""
PURPOSE:    Account lockout after repeated failed logins (SPEC 2.1), keyed per (audience, identifier) in Redis.
LAYER:      modules / auth
DEPENDS ON: Redis, core.security (HMAC, errors), static_data.cache_keys
USED BY:    customer and admin auth services (password login)

RULE: LOGIN_MAX_FAILURES failures within LOGIN_FAILURE_WINDOW_S lock the identifier for LOGIN_LOCKOUT_S (423).
      Keyed by identifier, not account, so probing unknown identifiers is throttled the same way (no enumeration).
SAFETY: identifiers are HMAC'd before use as keys, so Redis holds no phone numbers or emails.
Redis down: login routes are already fail-CLOSED at the rate limiter (auth group), and this raises 503 too.
"""

from __future__ import annotations

import contextlib

from redis.asyncio import Redis

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import AccountLockedError
from app.core.security.hashing import hmac_hex, mask_identifier
from app.core.surfaces import Surface
from app.modules.auth.revocation import REDIS_ERRORS

security_log = get_logger(LoggerName.SECURITY)


class LoginLockout:
    """Failure counter + lock flag per identifier."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.settings = settings
        self.env = settings.ENV.value

    def _keys(self, audience: Surface, identifier: str) -> tuple[str, str]:
        # Redis-only, short-lived state: hashing with the ACTIVE key is enough (a rotation just resets counters).
        digest = hmac_hex(self.settings.active_otp_pepper()[1], "login", audience.value, identifier.lower())
        return (
            infra_key(self.env, KeyPurpose.LOGIN_FAILURES, audience.value, digest),
            infra_key(self.env, KeyPurpose.LOCKOUT, audience.value, digest),
        )

    async def ensure_not_locked(self, audience: Surface, identifier: str) -> None:
        """Raise AccountLockedError (423 + Retry-After) while the lock is active."""
        _, lock_key = self._keys(audience, identifier)
        try:
            ttl = int(await self.redis.ttl(lock_key))
        except REDIS_ERRORS as exc:
            raise ServiceUnavailableError() from exc
        if ttl > 0 or ttl == -1:
            raise AccountLockedError(retry_after_s=ttl if ttl > 0 else self.settings.LOGIN_LOCKOUT_S)

    async def record_failure(self, audience: Surface, identifier: str) -> bool:
        """Count a failure; returns True if this failure triggered the lock."""
        fail_key, lock_key = self._keys(audience, identifier)
        try:
            pipe = self.redis.pipeline(transaction=True)
            pipe.incr(fail_key)
            pipe.expire(fail_key, self.settings.LOGIN_FAILURE_WINDOW_S, nx=True)
            failures = int((await pipe.execute())[0])
            if failures < self.settings.LOGIN_MAX_FAILURES:
                return False
            await self.redis.set(lock_key, b"1", ex=self.settings.LOGIN_LOCKOUT_S)
            await self.redis.delete(fail_key)
        except REDIS_ERRORS as exc:
            raise ServiceUnavailableError() from exc
        security_log.warning(
            "security.account_locked",
            audience=audience.value,
            identifier=mask_identifier(identifier),
            failures=failures,
            lockout_s=self.settings.LOGIN_LOCKOUT_S,
        )
        return True

    async def reset(self, audience: Surface, identifier: str) -> None:
        """Clear the failure counter after a successful login (best effort)."""
        fail_key, _ = self._keys(audience, identifier)
        with contextlib.suppress(*REDIS_ERRORS):
            await self.redis.delete(fail_key)
