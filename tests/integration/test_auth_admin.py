"""Admin auth + audience separation + force logout + sessions, against the throwaway Postgres."""

from __future__ import annotations

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import (
    ADMIN,
    CUSTOMER,
    PASSWORD,
    bearer,
    login_admin,
    otp_from_mailbox,
    register_customer,
    seed_admin,
)

pytestmark = pytest.mark.db


# ---------------------------------------------------------------- audience separation (both directions)
async def test_customer_token_rejected_on_admin_and_vice_versa(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    customer = await register_customer(db_app.client)
    admin = await login_admin(db_app.client)

    on_admin = await db_app.client.get(f"{ADMIN}/me", headers=bearer(customer["access_token"]))
    assert on_admin.status_code == 401
    assert on_admin.json()["errors"][0]["code"] == "WRONG_AUDIENCE"
    on_customer = await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(admin["access_token"]))
    assert on_customer.status_code == 401
    assert on_customer.json()["errors"][0]["code"] == "WRONG_AUDIENCE"
    # Refresh tokens cannot cross either.
    cross = await db_app.client.post(f"{ADMIN}/refresh", json={"refresh_token": customer["refresh_token"]})
    assert cross.json()["errors"][0]["code"] == "WRONG_AUDIENCE"
    # And each works on its own surface.
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(admin["access_token"]))).status_code == 200
    assert (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(customer["access_token"]))).status_code == 200


async def test_admin_route_without_token_is_401(db_app: DbApp) -> None:
    resp = await db_app.client.get(f"{ADMIN}/me")
    assert resp.status_code == 401
    assert resp.json()["errors"][0]["code"] == "UNAUTHORIZED"
    assert resp.headers["www-authenticate"].startswith("Bearer")


# ---------------------------------------------------------------- admin login / strict rotation
async def test_admin_login_me_and_strict_reuse(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    tokens = await login_admin(db_app.client)
    me = await db_app.client.get(f"{ADMIN}/me", headers=bearer(tokens["access_token"]))
    assert me.json()["data"]["email"] == "admin@example.com"
    await db_app.client.post(f"{ADMIN}/refresh", json={"refresh_token": tokens["refresh_token"]})
    # Admin grace window is 0: even an immediate replay revokes the family.
    replay = await db_app.client.post(f"{ADMIN}/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert replay.status_code == 401
    assert replay.json()["errors"][0]["code"] == "REFRESH_TOKEN_REUSED"


async def test_admin_wrong_password_and_unknown_email_look_identical(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    wrong = await db_app.client.post(f"{ADMIN}/login", json={"email": "admin@example.com", "password": "nope"})
    unknown = await db_app.client.post(f"{ADMIN}/login", json={"email": "ghost@example.com", "password": "nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["errors"] == unknown.json()["errors"]


# ---------------------------------------------------------------- sessions + force logout
async def test_sessions_list_and_revoke_own_session(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    laptop = await login_admin(db_app.client)
    phone = await login_admin(db_app.client)
    listed = await db_app.client.get(f"{ADMIN}/sessions", headers=bearer(laptop["access_token"]))
    sessions = listed.json()["data"]
    assert len(sessions) == 2
    assert [s["current"] for s in sessions if s["session_id"] == laptop["session_id"]] == [True]

    revoke = await db_app.client.delete(
        f"{ADMIN}/sessions/{phone['session_id']}", headers=bearer(laptop["access_token"])
    )
    assert revoke.status_code == 200
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(phone["access_token"]))).status_code == 401
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(laptop["access_token"]))).status_code == 200


async def test_cannot_revoke_someone_elses_session(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    await seed_admin(db_app.db, email="other@example.com")
    mine = await login_admin(db_app.client)
    theirs = await login_admin(db_app.client, email="other@example.com")
    resp = await db_app.client.delete(f"{ADMIN}/sessions/{theirs['session_id']}", headers=bearer(mine["access_token"]))
    assert resp.status_code == 404  # IDOR-safe: not 403
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(theirs["access_token"]))).status_code == 200


async def test_force_logout_customer_and_admin(db_app: DbApp) -> None:
    await seed_admin(db_app.db, roles=["SUPER_ADMIN"])
    victim_admin = await seed_admin(db_app.db, email="victim@example.com")
    actor = await login_admin(db_app.client)
    customer = await register_customer(db_app.client)
    customer_id = (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(customer["access_token"]))).json()["data"][
        "id"
    ]
    victim_tokens = await login_admin(db_app.client, email="victim@example.com")

    resp = await db_app.client.post(
        f"/api/v1/admin/customers/{customer_id}/force-logout", headers=bearer(actor["access_token"])
    )
    assert resp.status_code == 200 and resp.json()["data"]["token_version"] == 2
    resp = await db_app.client.post(
        f"/api/v1/admin/users/{victim_admin}/force-logout", headers=bearer(actor["access_token"])
    )
    assert resp.status_code == 200

    for surface, tokens in ((CUSTOMER, customer), (ADMIN, victim_tokens)):
        assert (await db_app.client.get(f"{surface}/me", headers=bearer(tokens["access_token"]))).status_code == 401
        bad = await db_app.client.post(f"{surface}/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert bad.status_code == 401
    missing = await db_app.client.post(
        "/api/v1/admin/users/01a0fa79-0000-7000-8000-000000000000/force-logout", headers=bearer(actor["access_token"])
    )
    assert missing.status_code == 404


# ---------------------------------------------------------------- 2FA skeleton + admin password reset
async def test_admin_two_factor_login(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(ADMIN_2FA_ENABLED=True)
    await seed_admin(app.db, twofa=True)
    step1 = await app.client.post(f"{ADMIN}/login", json={"email": "admin@example.com", "password": PASSWORD})
    data = step1.json()["data"]
    assert data["two_factor_required"] is True and data["tokens"] is None
    code = await otp_from_mailbox(app.client, "admin@example.com", channel="email")
    step2 = await app.client.post(f"{ADMIN}/login/2fa", json={"challenge_token": data["challenge_token"], "code": code})
    assert step2.status_code == 200
    assert (
        await app.client.get(f"{ADMIN}/me", headers=bearer(step2.json()["data"]["access_token"]))
    ).status_code == 200
    # A challenge token is not an access token.
    assert (await app.client.get(f"{ADMIN}/me", headers=bearer(data["challenge_token"]))).status_code == 401


async def test_admin_forgot_and_reset_password(db_app: DbApp) -> None:
    await seed_admin(db_app.db)
    old = await login_admin(db_app.client)
    assert (
        await db_app.client.post(f"{ADMIN}/forgot-password", json={"email": "admin@example.com"})
    ).status_code == 202
    code = await otp_from_mailbox(db_app.client, "admin@example.com", channel="email")
    reset = await db_app.client.post(
        f"{ADMIN}/reset-password",
        json={"email": "admin@example.com", "code": code, "new_password": "rotated-admin-passphrase"},
    )
    assert reset.status_code == 200
    assert (await db_app.client.get(f"{ADMIN}/me", headers=bearer(old["access_token"]))).status_code == 401
    await login_admin(db_app.client, password="rotated-admin-passphrase")
