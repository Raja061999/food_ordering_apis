"""Validate failure lockout when Redis is down: the same limit from a bounded in-process fallback; fail open ONLY if
the fallback itself errors."""

from __future__ import annotations

import uuid

import fakeredis
import pytest
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from app.algorithms.lru_ttl import FixedWindowCounter
from app.modules.coupons.errors import CouponValidationLockedError
from app.modules.coupons.validation import ValidationThrottle
from tests.conftest import make_settings

SETTINGS = make_settings()


def _down_redis() -> fakeredis.FakeAsyncRedis:
    server = fakeredis.FakeServer()
    server.connected = False  # every command raises ConnectionError
    return fakeredis.FakeAsyncRedis(server=server)


def _metric(op: str, outcome: str) -> float:
    return REGISTRY.get_sample_value("coupon_throttle_fallback_total", {"op": op, "outcome": outcome}) or 0.0


async def test_redis_down_still_locks_after_the_limit() -> None:
    throttle = ValidationThrottle(_down_redis(), SETTINGS, fallback=FixedWindowCounter(1000, 600))
    customer, other = uuid.uuid4(), uuid.uuid4()
    before = _metric("check", "fallback")
    for _ in range(SETTINGS.COUPON_VALIDATE_FAILURE_LIMIT):
        await throttle.ensure_allowed(customer, "10.0.0.1")
        await throttle.record_failure(customer, "10.0.0.1")
    with pytest.raises(CouponValidationLockedError) as locked:
        await throttle.ensure_allowed(customer, "10.0.0.2")  # same customer, new IP: still locked
    assert locked.value.headers is not None
    assert 0 < int(locked.value.headers["Retry-After"]) <= SETTINGS.COUPON_VALIDATE_FAILURE_WINDOW_S
    with pytest.raises(CouponValidationLockedError):
        await throttle.ensure_allowed(other, "10.0.0.1")  # other customer, same IP: still locked
    await throttle.ensure_allowed(other, "10.0.0.9")  # unrelated caller: allowed
    assert _metric("check", "fallback") > before


async def test_fails_open_only_when_the_fallback_itself_errors() -> None:
    class Broken(FixedWindowCounter):
        def count(self, key: str) -> int:
            raise RuntimeError("fallback broken")

        def incr(self, key: str) -> int:
            raise RuntimeError("fallback broken")

    throttle = ValidationThrottle(_down_redis(), SETTINGS, fallback=Broken(10, 600))
    customer = uuid.uuid4()
    before = _metric("check", "fail_open")
    with capture_logs() as logs:
        for _ in range(SETTINGS.COUPON_VALIDATE_FAILURE_LIMIT + 5):
            await throttle.record_failure(customer, "10.0.0.1")
        await throttle.ensure_allowed(customer, "10.0.0.1")  # no exception: open
    assert _metric("check", "fail_open") == before + 1
    assert any(e["event"] == "coupon_throttle.fail_open" and e["log_level"] == "error" for e in logs)


async def test_redis_up_never_touches_the_fallback() -> None:
    fallback = FixedWindowCounter(10, 600)
    throttle = ValidationThrottle(fakeredis.FakeAsyncRedis(), SETTINGS, fallback=fallback)
    customer = uuid.uuid4()
    for _ in range(SETTINGS.COUPON_VALIDATE_FAILURE_LIMIT):
        await throttle.record_failure(customer, "10.0.0.1")
    with pytest.raises(CouponValidationLockedError):
        await throttle.ensure_allowed(customer, "10.0.0.1")
    assert len(fallback) == 0


async def test_fallback_memory_is_bounded() -> None:
    fallback = FixedWindowCounter(100, 600)
    throttle = ValidationThrottle(_down_redis(), SETTINGS, fallback=fallback)
    for i in range(1000):  # a flood of distinct customers / IPs
        await throttle.record_failure(uuid.uuid4(), f"10.0.{i // 250}.{i % 250}")
    assert len(fallback) <= 100
