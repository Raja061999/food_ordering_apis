"""
Principal cache + Redis-down behavior of the access-token guard (amendment 2):
  - token_version/status cached in Redis: no Postgres auth query on a cache hit; invalidated on bump
  - customer + Redis down: fail OPEN on the blacklist, token_version still enforced from Postgres, security WARN
  - admin: the session row is checked in Postgres on EVERY request (Phase 2a patch), Redis up or down
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

import fakeredis
import pytest
from structlog.testing import capture_logs

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from tests.conftest import DbApp
from tests.integration.auth_helpers import ADMIN, CUSTOMER, bearer, db_fetch, login_admin, register_customer, seed_admin

pytestmark = pytest.mark.db


def _degraded(logs: list[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [e for e in logs if e["event"] == "auth.degraded_check"]


async def test_principal_cache_skips_postgres_on_hit_and_is_invalidated_on_bump(db_app: DbApp) -> None:
    tokens = await register_customer(db_app.client)
    headers = bearer(tokens["access_token"])
    first = await db_app.client.get(f"{CUSTOMER}/me", headers=headers)
    second = await db_app.client.get(f"{CUSTOMER}/me", headers=headers)
    # /me itself reads the customer row (1 query); the auth check adds 1 query only on a cache miss.
    assert first.headers["x-db-query-count"] == "2"
    assert second.headers["x-db-query-count"] == "1"

    customer_id = first.json()["data"]["id"]
    key = infra_key("test", KeyPurpose.PRINCIPAL, "customer", customer_id)
    client = fakeredis.FakeAsyncRedis(server=db_app.redis_server)
    assert await client.exists(key) == 1
    # Bump via change-password -> cache entry is deleted after commit; old token rejected.
    resp = await db_app.client.post(
        f"{CUSTOMER}/change-password",
        headers=headers,
        json={"current_password": "correct-horse-battery", "new_password": "new-passphrase-123"},
    )
    assert resp.status_code == 200
    assert await client.exists(key) == 0
    assert (await db_app.client.get(f"{CUSTOMER}/me", headers=headers)).status_code == 401


async def test_customer_redis_down_fails_open_on_blacklist_with_warning(db_app: DbApp) -> None:
    tokens = await register_customer(db_app.client)
    await db_app.client.post(f"{CUSTOMER}/logout", headers=bearer(tokens["access_token"]))  # jti blacklisted

    db_app.redis_server.connected = False
    with capture_logs() as logs:
        resp = await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(tokens["access_token"]))
    # ACCEPTED RISK (documented): the blacklist cannot be read, so a logged-out customer token is accepted until
    # it expires (<= 15 min). The degraded path is loud.
    assert resp.status_code == 200
    warn = _degraded(logs)
    assert warn and warn[0]["mode"] == "fail_open_blacklist" and warn[0]["log_level"] == "warning"


async def test_customer_redis_down_still_enforces_token_version(db_app: DbApp) -> None:
    await seed_admin(db_app.db, roles=["SUPER_ADMIN"])
    admin = await login_admin(db_app.client)
    tokens = await register_customer(db_app.client)
    customer_id = (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(tokens["access_token"]))).json()["data"][
        "id"
    ]

    db_app.redis_server.connected = False
    # Force logout while Redis is down: Postgres is updated; the Redis invalidation fails (logged, not fatal).
    with capture_logs() as logs:
        forced = await db_app.client.post(
            f"/api/v1/admin/customers/{customer_id}/force-logout", headers=bearer(admin["access_token"])
        )
    assert forced.status_code == 200
    # 1 attempt + 3 retries, then a security WARN (and revocation_mirror_failures_total, see test_metrics.py).
    failed = [e for e in logs if e["event"] == "auth.revocation_mirror_failed"]
    assert failed and all(e["attempts"] == 4 and e["log_level"] == "warning" for e in failed)

    with capture_logs() as logs:
        resp = await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(tokens["access_token"]))
    assert resp.status_code == 401 and resp.json()["errors"][0]["code"] == "TOKEN_REVOKED"
    assert _degraded(logs)[0]["mode"] == "fail_open_blacklist"


async def test_admin_session_is_checked_in_postgres_with_or_without_redis(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    logged_out = await login_admin(db_app.client)
    active = await login_admin(db_app.client)
    await db_app.client.post(f"{ADMIN}/logout", headers=bearer(logged_out["access_token"]))
    rows = await db_fetch(db_app.db, "SELECT count(*) AS n FROM auth_sessions WHERE revoked_at IS NOT NULL")
    assert rows[0]["n"] == 1

    for redis_up in (True, False):
        db_app.redis_server.connected = redis_up
        with capture_logs() as logs:
            revoked = await db_app.client.get(f"{ADMIN}/me", headers=bearer(logged_out["access_token"]))
            alive = await db_app.client.get(f"{ADMIN}/me", headers=bearer(active["access_token"]))
        assert revoked.status_code == 401 and revoked.json()["errors"][0]["code"] == "TOKEN_REVOKED"
        assert alive.status_code == 200
        # One PK lookup for the session check + one for /me itself. No degraded mode exists for admins.
        assert alive.headers["x-db-query-count"] == "2"
        assert not _degraded(logs)
