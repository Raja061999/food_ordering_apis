"""
PURPOSE:    Locking primitives (SPEC 2.7):
              - RedisLock: distributed mutex across processes (SET NX PX + unique token, Lua compare-and-delete
                release, Lua compare-and-extend, optional auto-extend while held).
              - Postgres advisory transaction locks: serialize work on a logical key inside one DB transaction.
LAYER:      core (infrastructure)
DEPENDS ON: redis asyncio, SQLAlchemy AsyncSession, static_data.cache_keys
USED BY:    checkout (one checkout per user/cart, Phase 5), scheduler leader election (Phase 4),
            invoice / KOT numbering (advisory, Phases 6-7)

Which one when:
    Redis lock     -> coordination that spans many DB transactions or no DB at all (leader election, "one checkout
                      at a time per user"). It is advisory: correctness still rests on DB constraints/row locks.
    Advisory lock  -> must be atomic with a DB write (gap-free invoice numbers). Released automatically at
                      COMMIT/ROLLBACK, so a crashed worker can never leave it held.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import time
from enum import IntEnum
from types import TracebackType
from typing import Any, Self

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import ConflictError
from app.core.logging import get_logger

log = get_logger()

# KEYS[1]=lock key, ARGV[1]=token. Delete only if we still own it (another holder may own it after our TTL expired).
_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
# KEYS[1]=lock key, ARGV[1]=token, ARGV[2]=ttl_ms
_EXTEND_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


class LockNotAcquiredError(ConflictError):
    """Another holder owns the lock (maps to 409 RESOURCE_LOCKED)."""

    code = ErrorCode.RESOURCE_LOCKED


def lock_key(env: str, *parts: str) -> str:
    """Key for a Redis lock, e.g. `lock_key("dev", "checkout", user_id)` -> `app:dev:lock:checkout:<id>`."""
    return infra_key(env, KeyPurpose.LOCK, *parts)


class RedisLock:
    """
    Distributed mutex on a single Redis node.

    SAFETY:
      - Unique random token per acquisition; release/extend are atomic compare-and-act Lua scripts, so we never
        delete a lock that expired and was re-acquired by someone else.
      - TTL bounds how long a crashed holder blocks others. With `auto_extend=True` a background task renews
        the TTL every ttl/3 while the block runs; if renewal fails, `lost` becomes True and a warning is logged.
      - Not a fencing mechanism: a paused process can outlive its TTL. Work protected by this lock must also be
        safe at the DB level (row locks / unique constraints). Single-node Redis, no Redlock (see CONCURRENCY.md).

    Params:
        key:                full Redis key (build with `lock_key`).
        ttl_ms:             lock lifetime.
        blocking_timeout_s: 0 = try once; >0 = retry until this deadline.
        retry_interval_s:   sleep between attempts (jittered).
    """

    def __init__(
        self,
        redis: Redis,
        key: str,
        *,
        ttl_ms: int = 10_000,
        blocking_timeout_s: float = 0.0,
        retry_interval_s: float = 0.05,
        auto_extend: bool = False,
    ) -> None:
        self.redis = redis
        self.key = key
        self.ttl_ms = ttl_ms
        self.blocking_timeout_s = blocking_timeout_s
        self.retry_interval_s = retry_interval_s
        self.auto_extend = auto_extend
        self.token = secrets.token_hex(16)
        self.lost = False
        self._extender: asyncio.Task[None] | None = None

    async def acquire(self) -> bool:
        """Try to take the lock (SET key token NX PX ttl), retrying until `blocking_timeout_s`. True on success."""
        deadline = time.monotonic() + self.blocking_timeout_s
        while True:
            if await self.redis.set(self.key, self.token, nx=True, px=self.ttl_ms):
                self.lost = False
                return True
            if time.monotonic() >= deadline:
                return False
            # Jitter avoids synchronized retry storms between waiters.
            await asyncio.sleep(self.retry_interval_s * (0.5 + secrets.randbelow(1000) / 1000))

    async def release(self) -> bool:
        """Release only if still owned. False means it had already expired (and maybe been re-acquired)."""
        result: Any = await self.redis.eval(_RELEASE_LUA, 1, self.key, self.token)
        return bool(result)

    async def extend(self, ttl_ms: int | None = None) -> bool:
        """Reset the TTL if still owned."""
        result: Any = await self.redis.eval(_EXTEND_LUA, 1, self.key, self.token, ttl_ms or self.ttl_ms)
        return bool(result)

    async def _keep_alive(self) -> None:
        interval = self.ttl_ms / 3000
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = await self.extend()
            except Exception as exc:  # noqa: BLE001 - any failure means we may have lost the lock
                log.warning("lock.extend_failed", key=self.key, error=type(exc).__name__)
                renewed = False
            if not renewed:
                self.lost = True
                log.warning("lock.lost", key=self.key)
                return

    async def __aenter__(self) -> Self:
        if not await self.acquire():
            raise LockNotAcquiredError("Resource is locked by another operation. Please retry.")
        if self.auto_extend:
            self._extender = asyncio.create_task(self._keep_alive(), name=f"lock-extend:{self.key}")
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._extender is not None:
            self._extender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._extender
            self._extender = None
        await self.release()


# ---------------------------------------------------------------- Postgres advisory locks
class AdvisoryNamespace(IntEnum):
    """
    First key of the two-int advisory lock. Separate namespaces mean an invoice key and a KOT key that happen
    to hash alike never block each other. RULE: append only; never renumber.
    """

    INVOICE_NUMBER = 1
    KOT_NUMBER = 2
    SCHEDULER_LEADER = 3
    RBAC_SUPER_ADMINS = 4  # serializes "remove/deactivate a SUPER_ADMIN" so two can't each remove "the other last one"
    CATALOG_CATEGORY_TREE = 5  # serializes category moves so two concurrent moves cannot form a cycle
    MEDIA_CLEANUP = 6  # one stale-upload cleanup run at a time
    MEDIA_REAPER = 7  # one stuck-PROCESSING reaper run at a time
    SCHEDULER_JOB = 8  # one run of a scheduled job at a time: the scheduler AND the manual script take it
    # 9c-2a: an outlet's rate-card set. SHARED by whoever prices a delivery from it (the rider-earnings consumer);
    # EXCLUSIVE by a card publish and the pending sweep. So "the card in force at t" cannot change between reading it
    # and committing the earning priced from it (ADR 0044). Always taken BEFORE any rider row.
    RIDER_RATE_CARDS = 9
    DEMO = 99


def advisory_key(key: str) -> int:
    """Stable signed 32-bit hash of a logical key (e.g. `"outlet:<id>:fy:2026"`). Same on every process."""
    digest = hashlib.blake2b(key.encode(), digest_size=4).digest()
    return int.from_bytes(digest, "big", signed=True)


async def advisory_xact_lock(session: AsyncSession, namespace: AdvisoryNamespace, key: str) -> None:
    """
    Block until the advisory lock is held; it is released automatically at COMMIT/ROLLBACK.

    SAFETY: must run inside a transaction (the UoW's). Hash collisions only cause extra serialization, never
    a correctness problem.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:ns AS integer), CAST(:k AS integer))"),
        {"ns": int(namespace), "k": advisory_key(key)},
    )


async def advisory_xact_lock_shared(session: AsyncSession, namespace: AdvisoryNamespace, key: str) -> None:
    """The SHARED form: many holders at once; blocks (and is blocked by) only the exclusive advisory_xact_lock."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock_shared(CAST(:ns AS integer), CAST(:k AS integer))"),
        {"ns": int(namespace), "k": advisory_key(key)},
    )


async def try_advisory_xact_lock(session: AsyncSession, namespace: AdvisoryNamespace, key: str) -> bool:
    """Non-blocking variant: True if acquired now, False if another transaction holds it."""
    result = await session.execute(
        text("SELECT pg_try_advisory_xact_lock(CAST(:ns AS integer), CAST(:k AS integer))"),
        {"ns": int(namespace), "k": advisory_key(key)},
    )
    return bool(result.scalar_one())
