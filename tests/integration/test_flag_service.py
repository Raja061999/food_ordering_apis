"""FlagService on real Postgres + (fake) Redis: in-process snapshot (0 DB / 0 Redis calls per evaluation), refresh via
pub/sub, via the version poll and via the Postgres resync, last-known-good on Redis or Postgres failure, coded defaults
only on a cold start with nothing, registry enforcement, never raising."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import fakeredis
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from app.common.static_data.feature_flags import Audience, FlagKey, FlagReason
from app.core.config import Settings
from app.modules.flags import service as flag_service_module
from app.modules.flags.evaluator import FlagContext
from app.modules.flags.service import FlagService
from tests.conftest import DbApp, make_settings
from tests.integration.coupon_support import sql

pytestmark = pytest.mark.db
KEY = FlagKey.COUPON_ROUNDING_V2
CTX = FlagContext(subject_id="customer-0001", audience=Audience.CUSTOMER)


async def set_flag(app: DbApp, key: str = KEY.value, *, enabled: bool = True, bps: int = 10_000, **extra: Any) -> None:
    rules = json.dumps(extra.get("rules", []))
    await sql(
        app.db,
        "INSERT INTO feature_flags (id, key, description, enabled, kill_switch, rollout_bps, rules, client_visible) "
        "VALUES (gen_random_uuid(), $1, '', $2, $3, $4, CAST($5 AS jsonb), false) "
        "ON CONFLICT (key) DO UPDATE SET enabled = EXCLUDED.enabled, kill_switch = EXCLUDED.kill_switch, "
        "rollout_bps = EXCLUDED.rollout_bps, rules = EXCLUDED.rules, version = feature_flags.version + 1",
        key,
        enabled,
        extra.get("kill", False),
        bps,
        rules,
    )


async def eventually(predicate: Callable[[], bool], within_s: float = 3.0) -> float:
    start = time.monotonic()
    while not predicate():
        if time.monotonic() - start > within_s:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)
    return time.monotonic() - start


@pytest.fixture
async def engine(db_app: DbApp) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(db_app.db.app_url)
    yield eng
    await eng.dispose()


def make(app: DbApp, engine: AsyncEngine, **overrides: Any) -> tuple[FlagService, Settings, fakeredis.FakeAsyncRedis]:
    settings = make_settings(DATABASE_URL=app.db.app_url, **overrides)
    redis = fakeredis.FakeAsyncRedis(server=app.redis_server)
    return FlagService(settings, async_sessionmaker(engine), redis), settings, redis


def age() -> float:
    return REGISTRY.get_sample_value("feature_flag_snapshot_age_seconds") or 0.0


# ---------------------------------------------------------------- cold start
async def test_cold_start_with_nothing_serves_coded_defaults_and_never_raises(db_app: DbApp) -> None:
    dead = create_async_engine("postgresql+asyncpg://food_app:x@127.0.0.1:9/none", connect_args={"timeout": 0.3})
    service = FlagService(
        make_settings(FLAG_POLL_INTERVAL_S=0.05), async_sessionmaker(dead), fakeredis.FakeAsyncRedis()
    )
    try:
        with capture_logs() as logs:
            await service.start()  # does not raise
            await asyncio.sleep(0.2)  # several cold retries
        result = service.evaluate(KEY, CTX)
        assert (result.value, result.reason) == (False, FlagReason.NO_SNAPSHOT)
        assert age() == -1
        warns = [e for e in logs if e["event"] == "feature_flags.refresh_failed"]
        assert len(warns) == 1 and warns[0]["source"] == "postgres"  # once per failure streak, not per retry
    finally:
        await service.stop()
        await dead.dispose()


# ---------------------------------------------------------------- refresh paths
async def test_pubsub_nudge_refreshes_other_processes(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, bps=0)
    reader, _, _ = make(db_app, engine, FLAG_POLL_INTERVAL_S=30)  # poll effectively off: pub/sub only
    writer, _, _ = make(db_app, engine)
    await reader.start()
    try:
        await asyncio.sleep(0.1)  # subscribed
        assert reader.evaluate(KEY, CTX).reason is FlagReason.ROLLOUT_OUT
        await set_flag(db_app, bps=10_000)
        await writer.announce()
        took = await eventually(lambda: reader.evaluate(KEY, CTX).value)
        assert took < 1.0
    finally:
        await reader.stop()


async def test_version_poll_catches_a_change_without_pubsub(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, bps=0)
    reader, _, redis = make(db_app, engine, FLAG_PUBSUB_ENABLED=False, FLAG_POLL_INTERVAL_S=0.1)
    await reader.start()
    try:
        await set_flag(db_app, bps=10_000)
        await redis.incr(reader.version_key)  # a bump whose nudge was lost
        took = await eventually(lambda: reader.evaluate(KEY, CTX).value)
        assert took < 1.0
    finally:
        await reader.stop()


async def test_postgres_resync_covers_a_redis_outage(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, bps=0)
    reader, _, _ = make(db_app, engine, FLAG_POLL_INTERVAL_S=0.05, FLAG_RESYNC_S=0.3)
    await reader.start()
    try:
        db_app.redis_server.connected = False
        await set_flag(db_app, bps=10_000)  # no bump, no nudge possible
        took = await eventually(lambda: reader.evaluate(KEY, CTX).value, within_s=3)
        assert took < 1.5
    finally:
        db_app.redis_server.connected = True
        await reader.stop()


# ---------------------------------------------------------------- last-known-good
async def test_redis_down_keeps_the_last_known_good_snapshot(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, bps=10_000)
    reader, _, _ = make(db_app, engine, FLAG_POLL_INTERVAL_S=0.05, FLAG_RESYNC_S=3600)
    await reader.start()
    before = REGISTRY.get_sample_value("feature_flag_refresh_failures_total", {"source": "redis_poll"}) or 0.0
    try:
        db_app.redis_server.connected = False
        with capture_logs() as logs:
            await asyncio.sleep(0.4)
        assert reader.evaluate(KEY, CTX).value is True  # still served from the snapshot
        assert (
            REGISTRY.get_sample_value("feature_flag_refresh_failures_total", {"source": "redis_poll"}) or 0
        ) > before
        assert sum(e["event"] == "feature_flags.refresh_failed" and e["source"] == "redis_poll" for e in logs) == 1
        assert age() >= 0.3  # the gauge shows how old the served snapshot is
    finally:
        db_app.redis_server.connected = True
        await reader.stop()


async def test_postgres_down_keeps_the_last_known_good_snapshot(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, bps=10_000)
    reader, _, _ = make(db_app, engine)
    assert await reader.refresh(cause="test")
    dead = create_async_engine("postgresql+asyncpg://food_app:x@127.0.0.1:9/none", connect_args={"timeout": 0.3})
    reader.factory = async_sessionmaker(dead)
    try:
        with capture_logs() as logs:
            for _ in range(3):
                assert await reader.refresh(cause="test") is False
        result = reader.evaluate(KEY, CTX)
        assert (result.value, result.reason) == (True, FlagReason.ROLLOUT_IN)
        assert sum(e["event"] == "feature_flags.refresh_failed" for e in logs) == 1
    finally:
        await dead.dispose()


# ---------------------------------------------------------------- request path cost + safety
async def test_evaluation_makes_no_db_query_and_no_redis_call(
    db_app: DbApp, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_flag(db_app, bps=5000)
    reader, _, redis = make(db_app, engine)
    assert await reader.refresh(cause="test")
    statements: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    redis_calls: list[Any] = []
    original: Callable[..., Any] = redis.execute_command

    async def counting(*args: Any, **kwargs: Any) -> Any:
        redis_calls.append(args[0])
        return await original(*args, **kwargs)

    monkeypatch.setattr(redis, "execute_command", counting)
    for n in range(1000):
        reader.evaluate(KEY, FlagContext(subject_id=f"customer-{n:05d}", audience=Audience.CUSTOMER))
    assert statements == [] and redis_calls == []


async def test_registry_is_enforced_on_load(db_app: DbApp, engine: AsyncEngine) -> None:
    await set_flag(db_app, "legacy.not_in_registry", bps=10_000)
    await sql(
        db_app.db,
        "INSERT INTO feature_flags (id, key, description, enabled, kill_switch, rollout_bps, rules, client_visible) "
        'VALUES (gen_random_uuid(), $1, \'\', true, false, 10000, \'[{"type": "eval", "code": "1"}]\', false)',
        FlagKey.CHECKOUT_PROMO_STRIP.value,
    )
    reader, _, _ = make(db_app, engine)
    with capture_logs() as logs:
        assert await reader.refresh(cause="test")
        assert await reader.refresh(cause="test")
    unknown = [e for e in logs if e["event"] == "feature_flags.unregistered_rows_ignored"]
    assert len(unknown) == 1 and unknown[0]["keys"] == ["legacy.not_in_registry"]  # WARN once, not per reload
    assert any(e["event"] == "feature_flags.invalid_rules" for e in logs)
    assert reader.evaluate("legacy.not_in_registry", CTX).reason is FlagReason.UNREGISTERED
    invalid = reader.evaluate(FlagKey.CHECKOUT_PROMO_STRIP, CTX)
    assert (invalid.value, invalid.reason) == (False, FlagReason.NOT_CONFIGURED)  # invalid rules -> safe default


async def test_evaluate_never_raises(db_app: DbApp, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    reader, _, _ = make(db_app, engine)
    await reader.refresh(cause="test")

    def boom(*_: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(flag_service_module, "evaluate", boom)
    result = reader.evaluate(KEY, CTX)
    assert (result.value, result.reason) == (False, FlagReason.ERROR)
