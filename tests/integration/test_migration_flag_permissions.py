"""Migration 0014 on a FRESH database: feature_flag:manage -> read / update / kill (role, ALLOW, DENY), downgrade
restores manage ONLY where `update` is held (an ADMIN-like read + kill holder is NOT escalated to manage), undo rows in
migration_undo_log, flag_changes append-only for every role, round trip upgrade -> downgrade -> upgrade."""

from __future__ import annotations

import uuid

import asyncpg
import pytest

from tests.conftest import _plain
from tests.integration.test_migration_session_split import _alembic, migration_db  # noqa: F401 - fixture

pytestmark = pytest.mark.db
NEW = {"feature_flag:read", "feature_flag:update", "feature_flag:kill"}


async def test_flag_permission_split_round_trip(migration_db: str) -> None:  # noqa: F811
    _alembic(migration_db, "upgrade", "0013")
    conn = await asyncpg.connect(_plain(migration_db))
    try:
        await conn.execute(
            "INSERT INTO permissions (code, module, description) VALUES ('feature_flag:manage', 'feature_flag', 'x')"
        )
        role, manager, denied, oncall = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO roles (id, name, description, is_system) VALUES ($1, 'RELEASE', '', false)", role
        )
        await conn.execute(
            "INSERT INTO role_permissions (role_id, permission_code) VALUES ($1, 'feature_flag:manage')", role
        )
        for admin in (manager, denied, oncall):
            await conn.execute(
                "INSERT INTO admin_users (id, email, name, status) VALUES ($1, $2, 'A', 'ACTIVE')",
                admin,
                f"{admin}@x.io",
            )
        await conn.execute(
            "INSERT INTO user_roles (id, admin_user_id, role_id) VALUES ($1, $2, $3)", uuid.uuid4(), manager, role
        )
        await conn.execute(
            "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect) "
            "VALUES ($1, $2, 'feature_flag:manage', 'DENY')",
            uuid.uuid4(),
            denied,
        )

        _alembic(migration_db, "upgrade", "0014")
        role_perms = {
            r[0] for r in await conn.fetch("SELECT permission_code FROM role_permissions WHERE role_id = $1", role)
        }
        assert role_perms == NEW
        denies = await conn.fetch(
            "SELECT permission_code, effect FROM user_permission_overrides WHERE admin_user_id = $1", denied
        )
        assert {(r[0], r[1]) for r in denies} == {(p, "DENY") for p in NEW}
        assert await conn.fetchval("SELECT count(*) FROM migration_undo_log WHERE revision = '0014'") == 1
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
            await conn.execute(
                "INSERT INTO flag_changes (id, flag_key, action, actor_audience, reason, after, version_after) "
                "VALUES (gen_random_uuid(), 'k', 'create', 'system', 'abc', '{}', 1); "
                "UPDATE flag_changes SET reason = 'rewritten'"
            )

        # An on-call user given read + kill AFTER the migration (ADMIN-like): a downgrade must not make them manager.
        for perm in ("feature_flag:read", "feature_flag:kill"):
            await conn.execute(
                "INSERT INTO user_permission_overrides (id, admin_user_id, permission_code, effect) "
                "VALUES ($1, $2, $3, 'ALLOW')",
                uuid.uuid4(),
                oncall,
                perm,
            )
        _alembic(migration_db, "downgrade", "0013")
        assert {
            r[0] for r in await conn.fetch("SELECT permission_code FROM role_permissions WHERE role_id = $1", role)
        } == {"feature_flag:manage"}
        overrides = {
            (r[0], r[1], r[2])
            for r in await conn.fetch("SELECT admin_user_id, permission_code, effect FROM user_permission_overrides")
        }
        assert overrides == {(denied, "feature_flag:manage", "DENY")}  # oncall NOT escalated to manage
        assert await conn.fetchval("SELECT to_regclass('flag_changes')") is None
        assert await conn.fetchval("SELECT count(*) FROM migration_undo_log WHERE revision = '0014'") == 0  # consumed

        _alembic(migration_db, "upgrade", "head")
        assert {
            r[0] for r in await conn.fetch("SELECT permission_code FROM role_permissions WHERE role_id = $1", role)
        } == NEW
    finally:
        await conn.close()
