"""Self-healing permission cache (3c-2 Part 0): a migration that changed grants but was NOT followed by
scripts/seed_rbac.py must not leave stale cached grants. At startup the API compares sha256(catalogue + Alembic
revision) with Redis under a lock and bumps the global version once when it changed."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.core.locks import lock_key
from app.modules.rbac import fingerprint as fp
from app.modules.rbac.cache import PermissionCacheProxy
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.auth_helpers import db_fetch, seed_admin, seed_outlet
from tests.integration.coupon_support import sql

pytestmark = pytest.mark.db
SETTINGS = make_settings()
GV = infra_key(SETTINGS.ENV.value, KeyPurpose.PERMISSIONS, "gv")


@pytest.fixture
async def factory(db_app: DbApp) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_app.db.app_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _redis(app: DbApp) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=app.redis_server)


async def _gv(redis: fakeredis.FakeAsyncRedis) -> int:
    return int(await redis.get(GV) or 0)


async def _head(app: DbApp) -> str:
    return str((await db_fetch(app.db, "SELECT version_num FROM alembic_version"))[0]["version_num"])


async def test_a_migration_without_seed_rbac_is_healed_at_the_next_boot(
    make_db_app: DbAppFactory, factory: async_sessionmaker[AsyncSession]
) -> None:
    probe = await make_db_app()  # one boot: stores the current fingerprint
    redis = _redis(probe)
    outlet = await seed_outlet(probe.db)
    admin = await seed_admin(probe.db, email="mgr@example.com", roles=[("OUTLET_MANAGER", outlet)])
    proxy = PermissionCacheProxy(redis, SETTINGS, factory)
    assert not (await proxy.get(admin)).allows("coupon:update", str(outlet))  # cached

    # "Migration": grants change in the DB and the schema revision moves; nobody runs seed_rbac.
    await sql(
        probe.db,
        "INSERT INTO role_permissions (role_id, permission_code) "
        "SELECT id, 'coupon:update' FROM roles WHERE name = 'OUTLET_MANAGER'",
    )
    await redis.set(fp.fingerprint_key(SETTINGS), fp.fingerprint("0012"))  # last bump happened at an older revision
    assert not (await proxy.get(admin)).allows("coupon:update", str(outlet))  # still the stale cached answer
    before = await _gv(redis)

    await make_db_app()  # the next boot heals
    assert await _gv(redis) == before + 1
    assert (await proxy.get(admin)).allows("coupon:update", str(outlet))
    assert await redis.get(fp.fingerprint_key(SETTINGS)) == fp.fingerprint(await _head(probe)).encode()


async def test_unchanged_fingerprint_does_not_bump(db_app: DbApp, factory: async_sessionmaker[AsyncSession]) -> None:
    redis = _redis(db_app)
    before = await _gv(redis)
    assert await fp.heal_permission_cache(redis, SETTINGS, factory) == fp.HealOutcome.UNCHANGED
    assert await _gv(redis) == before


async def test_instances_booting_together_bump_exactly_once(
    db_app: DbApp, factory: async_sessionmaker[AsyncSession]
) -> None:
    redis = _redis(db_app)
    await redis.delete(fp.fingerprint_key(SETTINGS))
    before = await _gv(redis)
    outcomes = await asyncio.gather(*(fp.heal_permission_cache(redis, SETTINGS, factory) for _ in range(5)))
    assert sorted(outcomes) == sorted([fp.HealOutcome.BUMPED] + [fp.HealOutcome.UNCHANGED] * 4)
    assert await _gv(redis) == before + 1


async def test_lock_held_by_another_instance_skips(
    db_app: DbApp, factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = _redis(db_app)
    await redis.delete(fp.fingerprint_key(SETTINGS))
    monkeypatch.setattr(fp, "LOCK_WAIT_S", 0.1)
    await redis.set(lock_key(SETTINGS.ENV.value, "rbac-fingerprint"), "someone-else", px=10_000)
    before = await _gv(redis)
    assert await fp.heal_permission_cache(redis, SETTINGS, factory) == fp.HealOutcome.SKIPPED
    assert await _gv(redis) == before


async def test_failed_bump_does_not_store_the_fingerprint(
    db_app: DbApp, factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    redis = _redis(db_app)
    await redis.delete(fp.fingerprint_key(SETTINGS))

    async def broken(self: PermissionCacheProxy) -> int:
        raise RedisConnectionError("down")

    monkeypatch.setattr(PermissionCacheProxy, "bump_global", broken)
    assert await fp.heal_permission_cache(redis, SETTINGS, factory) == fp.HealOutcome.ERROR
    assert await redis.get(fp.fingerprint_key(SETTINGS)) is None  # retried at the next boot
    monkeypatch.undo()
    assert await fp.heal_permission_cache(redis, SETTINGS, factory) == fp.HealOutcome.BUMPED


def test_fingerprint_is_stable_and_revision_sensitive() -> None:
    assert fp.fingerprint("0013") == fp.fingerprint("0013")
    assert fp.fingerprint("0013") != fp.fingerprint("0014")
    assert len({fp.fingerprint(str(uuid.uuid4())) for _ in range(5)}) == 5
