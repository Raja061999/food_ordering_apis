"""RedisLock semantics (fakeredis + Lua): exclusivity, safe release, timeouts, auto-extend; advisory key hashing."""

from __future__ import annotations

import asyncio

import fakeredis
import pytest

from app.core.locks import LockNotAcquiredError, RedisLock, advisory_key, lock_key


@pytest.fixture
def redis() -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis()


async def test_mutual_exclusion(redis: fakeredis.FakeAsyncRedis) -> None:
    key = lock_key("test", "checkout", "user-1")
    assert key == "app:test:lock:checkout:user-1"
    async with RedisLock(redis, key):
        with pytest.raises(LockNotAcquiredError):
            async with RedisLock(redis, key):
                pass
    async with RedisLock(redis, key):  # free again after release
        pass


async def test_release_never_deletes_someone_elses_lock(redis: fakeredis.FakeAsyncRedis) -> None:
    first = RedisLock(redis, "k", ttl_ms=50)
    assert await first.acquire()
    await asyncio.sleep(0.08)  # first's TTL expires
    second = RedisLock(redis, "k", ttl_ms=5_000)
    assert await second.acquire()
    assert await first.release() is False  # token mismatch: second's lock survives
    assert await redis.get("k") == second.token.encode()


async def test_blocking_acquire_waits_for_release(redis: fakeredis.FakeAsyncRedis) -> None:
    holder = RedisLock(redis, "k")
    await holder.acquire()

    async def release_soon() -> None:
        await asyncio.sleep(0.05)
        await holder.release()

    waiter = RedisLock(redis, "k", blocking_timeout_s=1.0, retry_interval_s=0.01)
    _, acquired = await asyncio.gather(release_soon(), waiter.acquire())
    assert acquired


async def test_auto_extend_keeps_lock_alive(redis: fakeredis.FakeAsyncRedis) -> None:
    async with RedisLock(redis, "k", ttl_ms=90, auto_extend=True) as lock:
        await asyncio.sleep(0.25)  # well past the TTL
        assert not lock.lost
        assert await redis.get("k") == lock.token.encode()
    assert await redis.get("k") is None


def test_advisory_key_is_stable_and_int32() -> None:
    key = advisory_key("outlet:42:fy:2026")
    assert key == advisory_key("outlet:42:fy:2026")
    assert -(2**31) <= key < 2**31
    assert key != advisory_key("outlet:43:fy:2026")
