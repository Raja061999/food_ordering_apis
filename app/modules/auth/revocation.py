"""
PURPOSE:    Redis-side token state: access-token jti blacklist, revoked session families, and the principal cache
            (token_version + active flag) that keeps Postgres off the hot path of every authenticated request.
LAYER:      modules / auth (infrastructure)
DEPENDS ON: Redis, static_data.cache_keys, core.logging
USED BY:    modules.auth.guard (reads), modules.auth.sessions / services (writes)

Write policy: Postgres is the source of truth. Revocations are committed to Postgres FIRST, then mirrored here with
3 retries (jittered backoff). A mirror that still fails increments revocation_mirror_failures_total and logs a
security WARN; exposure is bounded by the access-token lifetime (blacklist / sid keys) or PRINCIPAL_CACHE_TTL_S.
Only the CUSTOMER surface reads these keys; admin requests check auth_sessions in Postgres every time.
"""

from __future__ import annotations

import asyncio
import functools
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import orjson
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import REVOCATION_MIRROR_FAILURES
from app.core.surfaces import Surface
from app.modules.auth.repository import AuthState

security_log = get_logger(LoggerName.SECURITY)
REDIS_ERRORS = (RedisError, OSError, TimeoutError)
MIRROR_RETRIES = 3
MIRROR_BACKOFF_S = 0.05


@dataclass(frozen=True, slots=True)
class RevocationSnapshot:
    """Everything the guard needs from Redis, fetched in ONE round-trip (MGET)."""

    jti_blacklisted: bool
    session_revoked: bool
    cached_state: AuthState | None


class RevocationStore:
    """Thin, typed wrapper over the auth keys in Redis."""

    def __init__(self, redis: Redis, settings: Settings) -> None:
        self.redis = redis
        self.env = settings.ENV.value
        self.principal_ttl = settings.PRINCIPAL_CACHE_TTL_S
        self.session_key_ttl = settings.ACCESS_TOKEN_TTL_S + settings.JWT_LEEWAY_S

    # ------------------------------------------------------------ keys
    def _jti_key(self, audience: Surface, jti: str) -> str:
        return infra_key(self.env, KeyPurpose.JWT_BLACKLIST, audience.value, jti)

    def _sid_key(self, audience: Surface, sid: uuid.UUID) -> str:
        return infra_key(self.env, KeyPurpose.SESSION_REVOKED, audience.value, str(sid))

    def _principal_key(self, audience: Surface, subject_id: uuid.UUID) -> str:
        return infra_key(self.env, KeyPurpose.PRINCIPAL, audience.value, str(subject_id))

    # ------------------------------------------------------------ reads (raise on Redis failure: caller degrades)
    async def snapshot(self, audience: Surface, jti: str, sid: uuid.UUID, subject_id: uuid.UUID) -> RevocationSnapshot:
        """
        Blacklist + session + principal cache in one MGET.

        Raises:
            RedisError / OSError / TimeoutError: the guard decides the degraded path per audience.
        """
        jti_hit, sid_hit, principal_raw = await self.redis.mget(
            self._jti_key(audience, jti), self._sid_key(audience, sid), self._principal_key(audience, subject_id)
        )
        cached: AuthState | None = None
        if principal_raw is not None:
            data = orjson.loads(principal_raw)
            cached = AuthState(token_version=int(data["ver"]), active=bool(data["active"]))
        return RevocationSnapshot(jti_hit is not None, sid_hit is not None, cached)

    # ------------------------------------------------------------ writes (best effort, never raise)
    async def cache_state(self, audience: Surface, subject_id: uuid.UUID, state: AuthState) -> None:
        """Cache-aside fill after a Postgres read."""
        await self._best_effort(
            "cache_principal",
            lambda: self.redis.set(
                self._principal_key(audience, subject_id),
                orjson.dumps({"ver": state.token_version, "active": state.active}),
                ex=self.principal_ttl,
            ),
        )

    async def invalidate_state(self, audience: Surface, subject_id: uuid.UUID) -> None:
        """RULE: call after every token_version bump / status change, AFTER the DB commit."""
        await self._best_effort(
            "invalidate_principal", lambda: self.redis.delete(self._principal_key(audience, subject_id))
        )

    async def blacklist_jti(self, audience: Surface, jti: str, ttl_s: int) -> None:
        """Reject one access token until it would have expired anyway."""
        if ttl_s > 0:
            await self._best_effort(
                "blacklist_jti", lambda: self.redis.set(self._jti_key(audience, jti), b"1", ex=ttl_s)
            )

    async def revoke_sessions(self, audience: Surface, session_ids: list[uuid.UUID]) -> None:
        """Mark sessions revoked for the remaining lifetime of their access tokens."""
        for session_id in session_ids:
            key = self._sid_key(audience, session_id)
            await self._best_effort("revoke_session", functools.partial(self._set_flag, key, self.session_key_ttl))

    async def _set_flag(self, key: str, ttl_s: int) -> None:
        await self.redis.set(key, b"1", ex=ttl_s)

    async def _best_effort(self, operation: str, make_call: Callable[[], Awaitable[object]]) -> None:
        """
        Mirror a revocation to Redis: 1 attempt + MIRROR_RETRIES retries with jittered exponential backoff.

        On final failure: security WARN + revocation_mirror_failures_total. The revocation itself is already
        committed in Postgres; exposure is bounded by the access-token lifetime (customer surface only: admin
        requests check Postgres directly).
        """
        for attempt in range(MIRROR_RETRIES + 1):
            try:
                await make_call()
                return
            except REDIS_ERRORS as exc:
                if attempt == MIRROR_RETRIES:
                    REVOCATION_MIRROR_FAILURES.labels(operation=operation).inc()
                    security_log.warning(
                        "auth.revocation_mirror_failed",
                        operation=operation,
                        attempts=attempt + 1,
                        error=type(exc).__name__,
                    )
                    return
                await asyncio.sleep(MIRROR_BACKOFF_S * (2**attempt) * (0.5 + secrets.randbelow(1000) / 1000))
