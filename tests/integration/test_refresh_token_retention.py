"""Refresh-token pruning by the token's OWN expiry (5a-1 Part 0): rotated tokens past expires_at + grace are pruned
even in a LIVE session; unexpired rotated tokens stay, so reuse detection still revokes the family; replaying a
pruned token is a clean 401, never a 500."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.ids import uuid7_floor
from app.retention.policies import policy_named
from app.retention.pruner import prune
from app.scheduler.jobs import JobContext, timed_session_factory
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.auth_helpers import CUSTOMER, bearer, db_fetch, register_customer

pytestmark = pytest.mark.db


async def _prune_refresh_tokens(app: DbApp) -> dict[str, int]:
    engine = create_async_engine(app.db.app_url)
    try:
        ctx = JobContext(
            settings=make_settings(DATABASE_URL=app.db.app_url),
            session_factory=timed_session_factory(engine, statement_timeout_ms=5000, lock_timeout_ms=1000),
        )
        result = await prune(policy_named("refresh_tokens"), ctx)
    finally:
        await engine.dispose()
    assert result["complete"]
    return dict(result["deleted"])


async def _age_first_token(app: DbApp, *, expired_days_ago: int, ttl_days: int = 30) -> None:
    """Make the FIRST token look issued long ago: created (and its UUIDv7 id) ttl + expired days back, expired
    `expired_days_ago`. Safe to rewrite its id: no row's replaced_by points at the first token, and refresh looks
    tokens up by hash, not by id."""
    created = datetime.now(UTC) - timedelta(days=ttl_days + expired_days_ago)
    old_id = uuid.UUID(int=uuid7_floor(int(created.timestamp() * 1000)).int | secrets.randbits(62))
    conn = await asyncpg.connect(app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute(
            "UPDATE refresh_tokens SET id = $1, created_at = $2::timestamptz,"
            " expires_at = $2::timestamptz + make_interval(days => $3)"
            " WHERE id = (SELECT id FROM refresh_tokens ORDER BY created_at LIMIT 1)",
            old_id,
            created,
            ttl_days,
        )
    finally:
        await conn.close()


async def test_unexpired_rotated_tokens_survive_and_reuse_still_revokes_the_family(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(REFRESH_REUSE_GRACE_S_CUSTOMER=0)
    first = await register_customer(app.client)
    rotated = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    second = rotated.json()["data"]

    assert await _prune_refresh_tokens(app) == {"refresh_tokens": 0}  # R1 is used but NOT expired: kept

    reuse = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    assert reuse.status_code == 401
    assert reuse.json()["errors"][0]["code"] == "REFRESH_TOKEN_REUSED"
    me = await app.client.get(f"{CUSTOMER}/me", headers=bearer(second["access_token"]))
    assert me.json()["errors"][0]["code"] == "TOKEN_REVOKED"  # the whole family died


async def test_expired_rotated_tokens_of_a_live_session_are_pruned_and_replay_is_a_clean_401(
    make_db_app: DbAppFactory,
) -> None:
    app = await make_db_app(REFRESH_REUSE_GRACE_S_CUSTOMER=0)
    first = await register_customer(app.client)
    rotated = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    second = rotated.json()["data"]
    await _age_first_token(app, expired_days_ago=3)  # R1 (rotated) expired 3 days ago; the session is live

    assert await _prune_refresh_tokens(app) == {"refresh_tokens": 1}
    rows = await db_fetch(app.db, "SELECT used_at IS NOT NULL AS used FROM refresh_tokens")
    assert [r["used"] for r in rows] == [False]  # only the current (unused) token R2 is left
    sessions = await db_fetch(app.db, "SELECT revoked_at FROM auth_sessions")
    assert len(sessions) == 1 and sessions[0]["revoked_at"] is None  # the live session is untouched

    # R1's JWT is still signature-valid here (we aged only the row): the lookup misses -> 401, never 500
    replay = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    assert replay.status_code == 401
    assert replay.json()["errors"][0]["code"] == "TOKEN_INVALID"
    assert (await db_fetch(app.db, "SELECT revoked_at FROM auth_sessions"))[0]["revoked_at"] is None
    ok = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": second["refresh_token"]})
    assert ok.status_code == 200  # the legitimate current token still works


async def test_used_token_within_its_grace_is_kept(make_db_app: DbAppFactory) -> None:
    app = await make_db_app()
    first = await register_customer(app.client)
    await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    conn = await asyncpg.connect(app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:  # expired 1 hour ago: inside the 24 h grace
        await conn.execute("UPDATE refresh_tokens SET expires_at = now() - interval '1 hour' WHERE used_at IS NOT NULL")
    finally:
        await conn.close()
    assert await _prune_refresh_tokens(app) == {"refresh_tokens": 0}
