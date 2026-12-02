"""
PURPOSE:    Self-healing permission cache: at API startup, bump the global permission-cache version when the permission
            catalogue or the database schema revision changed since the last bump.
LAYER:      modules / rbac (startup)
DEPENDS ON: Redis (fingerprint key + lock), Postgres (alembic_version), static_data.permissions_catalogue,
            modules.rbac.cache
USED BY:    app.main lifespan

WHY: a migration can change grants (0013 split coupon:manage). The deploy runs `scripts/seed_rbac.py` afterwards,
     which bumps the cache, but a migration run WITHOUT it would leave every API process serving cached pre-migration
     grants until the TTL backstop (PERMISSION_CACHE_TTL_S). Fingerprint = sha256(catalogue codes + current Alembic
     revision); stored in Redis WITHOUT TTL; a mismatch at boot -> INCR the global version once.
CONCURRENCY: several instances boot together. A short Redis lock serializes the check; an instance that gets the lock
     after another one bumped sees the new fingerprint and does nothing (no double bump). If the lock is not obtained
     within the wait, the instance skips (the holder is doing it). Never blocks or fails startup: errors are logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from enum import StrEnum

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.permissions_catalogue import Permission
from app.core.config import Settings
from app.core.locks import RedisLock, lock_key
from app.core.logging import LoggerName, get_logger
from app.modules.auth.revocation import REDIS_ERRORS
from app.modules.rbac.cache import PermissionCacheProxy

security_log = get_logger(LoggerName.SECURITY)
LOCK_TTL_MS = 10_000
LOCK_WAIT_S = 3.0
STARTUP_BUDGET_S = 5.0


class HealOutcome(StrEnum):
    BUMPED = "bumped"
    UNCHANGED = "unchanged"
    SKIPPED = "skipped"  # another instance holds the lock
    ERROR = "error"


def fingerprint(revision: str | None) -> str:
    """sha256 over the sorted permission codes + the schema revision (stable across processes and hosts)."""
    payload = json.dumps({"permissions": sorted(p.value for p in Permission), "revision": revision})
    return hashlib.sha256(payload.encode()).hexdigest()


def fingerprint_key(settings: Settings) -> str:
    return infra_key(settings.ENV.value, KeyPurpose.PERMISSIONS, "fingerprint")


async def _revision(factory: async_sessionmaker[AsyncSession]) -> str | None:
    async with factory() as session:
        return (await session.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()


async def heal_on_startup(redis: Redis, settings: Settings, factory: async_sessionmaker[AsyncSession]) -> HealOutcome:
    """Lifespan wrapper: bounded so a slow Redis / Postgres can never stall startup."""
    try:
        return await asyncio.wait_for(heal_permission_cache(redis, settings, factory), timeout=STARTUP_BUDGET_S)
    except TimeoutError:
        security_log.warning("rbac.permission_fingerprint_failed", error="TimeoutError")
        return HealOutcome.ERROR


async def heal_permission_cache(
    redis: Redis, settings: Settings, factory: async_sessionmaker[AsyncSession]
) -> HealOutcome:
    """Compare the fingerprint with Redis under a lock; bump the global version if it changed. Never raises."""
    lock = RedisLock(
        redis, lock_key(settings.ENV.value, "rbac-fingerprint"), ttl_ms=LOCK_TTL_MS, blocking_timeout_s=LOCK_WAIT_S
    )
    try:
        current = fingerprint(await _revision(factory))
        if not await lock.acquire():
            security_log.info("rbac.permission_fingerprint", outcome=HealOutcome.SKIPPED)
            return HealOutcome.SKIPPED
        try:
            stored = await redis.get(fingerprint_key(settings))
            stored_text = stored.decode() if isinstance(stored, bytes) else stored
            if stored_text == current:
                return HealOutcome.UNCHANGED
            # bump_global RAISES on failure: the fingerprint is stored only after a successful bump (else retried
            # at the next boot), never "healed" on paper while the cache stays stale.
            version = await PermissionCacheProxy(redis, settings, factory).bump_global()
            await redis.set(fingerprint_key(settings), current)  # no TTL: it must outlive any cache entry
            security_log.warning(
                "rbac.permission_cache_healed",
                reason="catalogue or schema revision changed since the last bump",
                previous=(stored_text or "")[:12],
                current=current[:12],
                global_version=version,
            )
            return HealOutcome.BUMPED
        finally:
            await lock.release()
    except (SQLAlchemyError, *REDIS_ERRORS) as exc:
        security_log.warning("rbac.permission_fingerprint_failed", error=type(exc).__name__)
        return HealOutcome.ERROR
