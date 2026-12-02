"""Migration 0013 retires `coupon:manage` for coupon:create / read / update / delete. From a FRESH database:
base -> 0012 -> head -> 0012 -> head on real data: a ROLE holding manage, a user ALLOW override and a user DENY override
keep their meaning in both directions; each run writes an audit entry, but the downgrade reads only
`migration_undo_log` (audit_logs is truncated before it, as a retention job might); the deploy step after migrations
(seed_rbac -> sync_and_invalidate) bumps the global permission-cache version, so a payload cached BEFORE the migration
is never served again."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import asyncpg
import fakeredis
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.modules.rbac.cache import PermissionCacheProxy
from app.modules.rbac.seed import sync_and_invalidate
from tests.conftest import _plain, make_settings
from tests.integration.test_migration_session_split import _alembic, migration_db  # noqa: F401 - fixture

pytestmark = pytest.mark.db
NEW = ("coupon:create", "coupon:read", "coupon:update", "coupon:delete")
WRITES = ("coupon:create", "coupon:update", "coupon:delete")


@pytest.fixture
def ids() -> Iterator[dict[str, uuid.UUID]]:
    yield {k: uuid.uuid4() for k in ("role", "with_role", "allowed", "denied", "escalated")}


async def _seed_0012(conn: asyncpg.Connection, ids: dict[str, uuid.UUID]) -> None:
    for code, desc in (("coupon:manage", "Create and edit coupons"), ("coupon:read", "View coupons")):
        await conn.execute(
            "INSERT INTO permissions (code, module, description) VALUES ($1, 'coupon', $2) ON CONFLICT DO NOTHING",
            code,
            desc,
        )
    await conn.execute(
        "INSERT INTO roles (id, name, description, is_system) VALUES ($1, 'PROMO_TEAM', '', false)", ids["role"]
    )
    await conn.executemany(
        "INSERT INTO role_permissions (role_id, permission_code) VALUES ($1, $2)",
        [(ids["role"], "coupon:manage"), (ids["role"], "coupon:read")],
    )
    for key in ("with_role", "allowed", "denied", "escalated"):
        await conn.execute(
            "INSERT INTO admin_users (id, email, name, status) VALUES ($1, $2, 'A', 'ACTIVE')", ids[key], f"{key}@x.io"
        )
    for key in ("with_role", "denied"):  # `denied` holds the role AND a DENY override: deny must win
        await conn.execute(
            "INSERT INTO user_roles (id, admin_user_id, role_id) VALUES ($1, $2, $3)",
            uuid.uuid4(),
            ids[key],
            ids["role"],
        )
    # `escalated` already had an explicit ALLOW on coupon:read plus a DENY on manage: the upgrade must turn the read
    # ALLOW into DENY (deny wins) and the downgrade must turn it back into ALLOW.
    for key, code, effect in (
        ("allowed", "coupon:manage", "ALLOW"),
        ("denied", "coupon:manage", "DENY"),
        ("escalated", "coupon:read", "ALLOW"),
        ("escalated", "coupon:manage", "DENY"),
    ):
        await conn.execute(
            "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect) "
            "VALUES ($1, $2, $3, $4)",
            uuid.uuid4(),
            ids[key],
            code,
            effect,
        )


async def _grants(conn: asyncpg.Connection, ids: dict[str, uuid.UUID]) -> dict[str, object]:
    role = {
        r["permission_code"]
        for r in await conn.fetch("SELECT permission_code FROM role_permissions WHERE role_id = $1", ids["role"])
    }
    overrides = {
        (str(r["admin_user_id"]), r["permission_code"], r["effect"])
        for r in await conn.fetch("SELECT admin_user_id, permission_code, effect FROM user_permission_overrides")
    }
    return {"role": role, "overrides": overrides}


async def test_manage_holders_keep_working_through_upgrade_downgrade_upgrade(  # noqa: PLR0915 - one scenario
    migration_db: str,  # noqa: F811
    ids: dict[str, uuid.UUID],
) -> None:
    settings = make_settings()
    redis = fakeredis.FakeAsyncRedis()
    engine = create_async_engine(migration_db, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    proxy = PermissionCacheProxy(redis, settings, factory)
    gv_key = infra_key(settings.ENV.value, KeyPurpose.PERMISSIONS, "gv")
    conn = None
    try:
        _alembic(migration_db, "upgrade", "0012")
        conn = await asyncpg.connect(_plain(migration_db))
        await _seed_0012(conn, ids)

        # A running API process caches the pre-migration answer.
        before = await proxy.get(ids["with_role"])
        assert before.allows("coupon:manage") and not before.allows("coupon:update")
        gv_before = int(await redis.get(gv_key) or 0)

        # ---- upgrade
        _alembic(migration_db, "upgrade", "head")
        grants = await _grants(conn, ids)
        assert grants["role"] == set(NEW)
        a, d, e = str(ids["allowed"]), str(ids["denied"]), str(ids["escalated"])
        upgraded = {(a, p, "ALLOW") for p in NEW} | {(d, p, "DENY") for p in NEW} | {(e, p, "DENY") for p in NEW}
        assert grants["overrides"] == upgraded
        assert await conn.fetchval("SELECT count(*) FROM permissions WHERE code = 'coupon:manage'") == 0
        audit = await conn.fetchrow(
            "SELECT actor_audience, entity_id, after FROM audit_logs WHERE action = 'rbac.permission.renamed' "
            "AND entity_id = 'coupon:manage'"
        )
        assert audit is not None and (audit["actor_audience"], audit["entity_id"]) == ("system", "coupon:manage")
        assert '"role_grants_moved": 1' in audit["after"] and '"overrides_moved": 3' in audit["after"]
        undo_rows = await conn.fetch(
            "SELECT revision, direction, payload FROM migration_undo_log WHERE revision = '0013'"
        )
        assert [(r["revision"], r["direction"]) for r in undo_rows] == [("0013", "upgrade")]
        assert '"coupon:read"' in undo_rows[0]["payload"] and "audit_logs" not in undo_rows[0]["payload"]

        # Until the deploy step runs, the cached pre-migration payload is still served (why the bump exists) ...
        assert (await proxy.get(ids["with_role"])).allows("coupon:manage")
        # ... the deploy step (scripts/seed_rbac.py -> sync_and_invalidate) bumps the global version once.
        await sync_and_invalidate(factory, proxy)
        assert int(await redis.get(gv_key) or 0) == gv_before + 1
        for key, expected in (("with_role", True), ("allowed", True), ("denied", False), ("escalated", False)):
            effective = await proxy.get(ids[key])
            assert [effective.allows(p) for p in NEW] == [expected] * 4, key
            assert not effective.allows("coupon:manage")

        # ---- downgrade: manage comes back exactly where a write permission was held (DENY still wins).
        # The retention job may have pruned audit_logs: the downgrade must not depend on it.
        await conn.execute("TRUNCATE audit_logs")
        _alembic(migration_db, "downgrade", "0012")
        assert await conn.fetchval("SELECT to_regclass('migration_undo_log')") is None  # dropped LAST, after use
        grants = await _grants(conn, ids)
        assert grants["role"] == {"coupon:manage", "coupon:read"}
        assert grants["overrides"] == {
            (a, "coupon:manage", "ALLOW"),
            (d, "coupon:manage", "DENY"),
            (e, "coupon:manage", "DENY"),
            (e, "coupon:read", "ALLOW"),  # escalation reversed; no derived DENY on read is left behind
        }
        assert await conn.fetchval("SELECT count(*) FROM permissions WHERE code = ANY($1)", list(WRITES)) == 0
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM audit_logs "
                "WHERE action = 'rbac.permission.restored' AND entity_id = 'coupon:manage'"
            )
            == 1
        )

        # ---- upgrade again: same result (idempotent mapping), one more audited run
        _alembic(migration_db, "upgrade", "head")
        grants = await _grants(conn, ids)
        assert grants["role"] == set(NEW)
        assert grants["overrides"] == upgraded
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM audit_logs "
                "WHERE action = 'rbac.permission.renamed' AND entity_id = 'coupon:manage'"
            )
            == 1
        )
        assert await conn.fetchval("SELECT count(*) FROM migration_undo_log WHERE revision = '0013'") == 1  # fresh
        await sync_and_invalidate(factory, proxy)
        assert int(await redis.get(gv_key) or 0) == gv_before + 2
        assert not (await proxy.get(ids["denied"])).allows("coupon:update")
    finally:
        if conn is not None:
            await conn.close()
        await engine.dispose()
        await redis.aclose()
