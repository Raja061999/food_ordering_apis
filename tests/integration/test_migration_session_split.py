"""Migration 0004 (session split) backfills existing rows in place and is reversible, on a dedicated scratch DB."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from tests.conftest import ROOT, ScratchDb, _plain, _with_db

pytestmark = pytest.mark.db


@pytest.fixture
async def migration_db(scratch_db: ScratchDb) -> AsyncIterator[str]:
    """A second throwaway DB that we can move between revisions freely."""
    name = f"food_mig_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(_plain(scratch_db.admin_url))
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield _with_db(scratch_db.admin_url, name)
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


def _alembic(url: str, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**os.environ, "MIGRATION_DATABASE_URL": url},
        check=True,
        capture_output=True,
    )


async def test_split_backfills_and_downgrade_restores(migration_db: str) -> None:
    _alembic(migration_db, "upgrade", "0003")
    conn = await asyncpg.connect(_plain(migration_db))
    now = datetime.now(UTC)
    fam_live, fam_revoked, subject = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    legacy = [  # (id, family, hash, created, used, revoked)
        (uuid.uuid4(), fam_live, "a" * 64, now - timedelta(minutes=9), now - timedelta(minutes=5), None),
        (uuid.uuid4(), fam_live, "b" * 64, now - timedelta(minutes=5), None, None),
        (uuid.uuid4(), fam_revoked, "c" * 64, now - timedelta(minutes=3), None, now - timedelta(minutes=1)),
    ]
    try:
        for row_id, family, token_hash, created, used, revoked in legacy:
            await conn.execute(
                "INSERT INTO auth_sessions (id, family_id, audience, subject_id, refresh_token_hash, device_name, "
                "created_at, used_at, revoked_at, expires_at) VALUES ($1,$2,'customer',$3,$4,'Pixel',$5,$6,$7,$8)",
                row_id,
                family,
                subject,
                token_hash,
                created,
                used,
                revoked,
                now + timedelta(days=30),
            )
        await conn.close()

        # Upgrade: one session per family, one refresh token per old row, chained.
        _alembic(migration_db, "upgrade", "0004")
        conn = await asyncpg.connect(_plain(migration_db))
        sessions = {r["id"]: r for r in await conn.fetch("SELECT * FROM auth_sessions")}
        assert set(sessions) == {fam_live, fam_revoked}
        assert sessions[fam_live]["revoked_at"] is None and sessions[fam_revoked]["revoked_at"] is not None
        assert sessions[fam_live]["created_at"] == legacy[0][3]
        tokens = {r["id"]: r for r in await conn.fetch("SELECT * FROM refresh_tokens")}
        assert len(tokens) == 3
        assert tokens[legacy[0][0]]["replaced_by"] == legacy[1][0]  # used token points at its successor
        assert tokens[legacy[1][0]]["replaced_by"] is None
        assert {t["session_id"] for t in tokens.values()} == {fam_live, fam_revoked}
        await conn.close()

        # Downgrade: the original rows come back (revocation copied from the session).
        _alembic(migration_db, "downgrade", "0003")
        conn = await asyncpg.connect(_plain(migration_db))
        restored = {r["id"]: r for r in await conn.fetch("SELECT * FROM auth_sessions")}
        assert set(restored) == {r[0] for r in legacy}
        for row_id, family, token_hash, _, used, revoked in legacy:
            assert restored[row_id]["family_id"] == family
            assert restored[row_id]["refresh_token_hash"] == token_hash
            assert restored[row_id]["used_at"] == used
            assert (restored[row_id]["revoked_at"] is None) == (revoked is None)
    finally:
        await conn.close()
