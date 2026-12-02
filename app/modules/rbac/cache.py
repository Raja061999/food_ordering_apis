"""
PURPOSE:    PermissionCacheProxy: serves an admin's EffectivePermissions from Redis, loading from Postgres only on a
            miss, with version-based invalidation.
LAYER:      modules / rbac (infrastructure)
DEPENDS ON: Redis, modules.rbac.repository (loader), core.metrics, core.logging
USED BY:    modules.rbac.dependencies (every permission check), service (invalidation after commit)

Keys (all under app:{env}:perm:*):
  gv            global RBAC version  -> INCR when a ROLE definition changes (affects many users at once)
  uv:{admin}    user version         -> INCR when that user's assignments / overrides / status change
  p:{admin}     payload {gv, uv, effective permissions}, TTL = PERMISSION_CACHE_TTL_S (safety net)
Hit = ONE `MGET gv uv:{admin} p:{admin}` and the payload's stamped versions equal the current ones -> 0 DB queries.
Why versions instead of DEL: a request that read Postgres just BEFORE a change could otherwise write its stale result
AFTER the invalidation. The payload is stamped with the versions read before the DB load, so a later INCR makes it
mismatch forever. Version keys never expire (an expired counter could re-match an old payload).

Failure policy (fail closed):
  Redis down on read  -> load from Postgres, security WARN `rbac.permission_cache_unavailable`.
  Postgres down too   -> ServiceUnavailableError (503). Never "allow by default".
  Invalidation fails  -> 3 retries, then security WARN + permission_cache_invalidation_failures_total; staleness is
                         bounded by PERMISSION_CACHE_TTL_S.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import uuid
from collections.abc import Awaitable, Callable

import orjson
from redis.asyncio import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.core.logging import LoggerName, get_logger
from app.core.metrics import PERMISSION_CACHE_INVALIDATION_FAILURES
from app.modules.auth.revocation import REDIS_ERRORS
from app.modules.rbac.effective import EffectivePermissions
from app.modules.rbac.repository import RbacRepository

security_log = get_logger(LoggerName.SECURITY)
INVALIDATION_RETRIES = 3


def _text(raw: bytes | str | None) -> str:
    """A version counter as text ("0" when it was never set)."""
    if raw is None:
        return "0"
    return raw.decode() if isinstance(raw, bytes) else raw


class PermissionCacheProxy:
    """
    PATTERN: Proxy (caching proxy). Same question as the real subject ("what may admin X do?"), answered from Redis
        when possible; the real subject is the Postgres loader (RbacRepository.effective_rows).

    WHY: the check runs on EVERY admin request. Loading roles + overrides from Postgres each time costs a query per
        request; the proxy makes the common case one Redis round-trip while staying exactly as correct, because
        every write path invalidates explicitly (after commit).

    HOW TO EXTEND: new inputs to the permission decision (e.g. outlet suspensions in Phase 3) must (1) be loaded by
        RbacRepository.effective_rows and (2) call invalidate_user / invalidate_all from their write paths.

    USED BY: modules.rbac.dependencies.PermissionChecker, RbacService / AdminUserService (invalidation).
    """

    def __init__(self, redis: Redis, settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.redis = redis
        self.session_factory = session_factory
        self.ttl = settings.PERMISSION_CACHE_TTL_S
        self.env = settings.ENV.value

    def _key(self, *parts: str) -> str:
        return infra_key(self.env, KeyPurpose.PERMISSIONS, *parts)

    async def get(self, admin_id: uuid.UUID) -> EffectivePermissions:
        """Effective permissions of one admin (cache hit: 1 Redis call, 0 queries)."""
        gv_key, uv_key, payload_key = self._key("gv"), self._key("uv", str(admin_id)), self._key("p", str(admin_id))
        try:
            gv_raw, uv_raw, payload_raw = await self.redis.mget(gv_key, uv_key, payload_key)
        except REDIS_ERRORS as exc:
            security_log.warning(
                "rbac.permission_cache_unavailable", mode="postgres_fallback", error=type(exc).__name__
            )
            return await self._load(admin_id)

        gv, uv = _text(gv_raw), _text(uv_raw)
        if payload_raw is not None:
            payload = orjson.loads(payload_raw)
            if payload.get("gv") == gv and payload.get("uv") == uv:
                return EffectivePermissions.from_json(payload["perms"])

        effective = await self._load(admin_id)
        with contextlib.suppress(*REDIS_ERRORS):  # a failed fill only costs another miss
            # Stamped with the versions read BEFORE the load (see module docstring).
            await self.redis.set(
                payload_key, orjson.dumps({"gv": gv, "uv": uv, "perms": effective.to_json()}), ex=self.ttl
            )
        return effective

    async def _load(self, admin_id: uuid.UUID) -> EffectivePermissions:
        """The real subject. SAFETY: any DB failure is a 503, never an implicit allow."""
        try:
            async with self.session_factory() as session:
                rows = await RbacRepository(session).effective_rows(admin_id)
        except (SQLAlchemyError, OSError) as exc:
            raise ServiceUnavailableError("Permission check unavailable. Please retry.") from exc
        return EffectivePermissions.from_rows(str(admin_id), rows)

    # ------------------------------------------------------------ invalidation (call AFTER commit)
    async def invalidate_user(self, admin_id: uuid.UUID) -> None:
        """A user's assignments / overrides / status changed."""
        await self._with_retries("user", lambda: self.redis.incr(self._key("uv", str(admin_id))))

    async def bump_global(self) -> int:
        """INCR the global version ONCE, raising on Redis errors (callers that must know it happened)."""
        return int(await self.redis.incr(self._key("gv")))

    async def invalidate_all(self) -> None:
        """A role definition changed (affects every holder)."""
        await self._with_retries("global", lambda: self.redis.incr(self._key("gv")))

    async def _with_retries(self, scope: str, call: Callable[[], Awaitable[object]]) -> None:
        for attempt in range(INVALIDATION_RETRIES + 1):
            try:
                await call()
                return
            except REDIS_ERRORS as exc:
                if attempt == INVALIDATION_RETRIES:
                    PERMISSION_CACHE_INVALIDATION_FAILURES.labels(scope=scope).inc()
                    security_log.warning(
                        "rbac.permission_cache_invalidation_failed", scope=scope, error=type(exc).__name__
                    )
                    return
                await asyncio.sleep(0.05 * (2**attempt) * (0.5 + secrets.randbelow(1000) / 1000))
