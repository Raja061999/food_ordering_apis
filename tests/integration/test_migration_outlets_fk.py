"""Migration 0008: the FK user_roles.outlet_id -> outlets.id refuses to proceed when existing rows reference
outlets that do not exist (no silent data loss), succeeds once they are fixed, and is reversible."""

from __future__ import annotations

import subprocess
import uuid

import asyncpg
import pytest

from tests.conftest import ScratchDb, _plain
from tests.integration.test_migration_session_split import _alembic, migration_db  # noqa: F401 - fixture

pytestmark = pytest.mark.db


async def test_orphan_outlet_ids_abort_then_fixed_rows_migrate(migration_db: str, scratch_db: ScratchDb) -> None:  # noqa: F811
    _alembic(migration_db, "upgrade", "0007")
    conn = await asyncpg.connect(_plain(migration_db))
    try:
        admin_id, orphan_outlet = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO admin_users (id, email, name, status) VALUES ($1, 'm@example.com', 'M', 'ACTIVE')", admin_id
        )
        role_id = await conn.fetchval(
            "INSERT INTO roles (id, name, description, is_system) VALUES ($1, 'TEST_ROLE', '', false) RETURNING id",
            uuid.uuid4(),
        )
        await conn.execute(
            "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) VALUES ($1, $2, $3, $4)",
            uuid.uuid4(),
            admin_id,
            role_id,
            orphan_outlet,
        )

        with pytest.raises(subprocess.CalledProcessError) as failed:
            _alembic(migration_db, "upgrade", "0008")
        assert b"reference outlets that do not exist" in failed.value.stderr
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0007"  # rolled back
        assert await conn.fetchval("SELECT to_regclass('outlets')") is None

        await conn.execute("DELETE FROM user_roles WHERE outlet_id = $1", orphan_outlet)
        _alembic(migration_db, "upgrade", "head")
        fk = await conn.fetchrow(
            "SELECT convalidated FROM pg_constraint WHERE conname = 'fk_user_roles_outlet_id_outlets'"
        )
        assert fk is not None and fk["convalidated"] is True
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) VALUES ($1, $2, $3, $4)",
                uuid.uuid4(),
                admin_id,
                role_id,
                uuid.uuid4(),
            )
    finally:
        await conn.close()
    _alembic(migration_db, "downgrade", "0007")
