"""Customer auth against a real (throwaway) Postgres: registration, login, lockout, OTP, rotation, reuse, logout."""

from __future__ import annotations

import asyncio

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import (
    CUSTOMER,
    PASSWORD,
    bearer,
    db_fetch,
    login_customer,
    otp_from_mailbox,
    register_customer,
)

pytestmark = pytest.mark.db
PHONE = "+919876543201"


# ---------------------------------------------------------------- registration
async def test_register_verify_then_me(db_app: DbApp) -> None:
    client = db_app.client
    resp = await client.post(
        f"{CUSTOMER}/register",
        json={"phone": PHONE, "name": "Priya", "password": PASSWORD, "email": "Priya@Example.com"},
    )
    assert resp.status_code == 202
    assert resp.json()["data"] == {"sent_to": "+91********01", "expires_in_s": 300, "resend_after_s": 0}
    # SAFETY: only the HMAC of the code is persisted.
    code = await otp_from_mailbox(client, PHONE)
    otp_rows = await db_fetch(db_app.db, "SELECT code_hash FROM otp_codes")
    assert len(otp_rows) == 1 and code not in otp_rows[0]["code_hash"] and len(otp_rows[0]["code_hash"]) == 64

    resp = await client.post(f"{CUSTOMER}/register/verify", json={"phone": PHONE, "code": code})
    assert resp.status_code == 200
    tokens = resp.json()["data"]
    me = await client.get(f"{CUSTOMER}/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 200
    assert me.json()["data"]["status"] == "ACTIVE"
    assert me.json()["data"]["email"] == "priya@example.com"


async def test_verified_phone_cannot_register_again(db_app: DbApp) -> None:
    await register_customer(db_app.client)
    resp = await db_app.client.post(f"{CUSTOMER}/register", json={"phone": PHONE, "name": "X"})
    assert resp.status_code == 409


async def test_unverified_account_cannot_password_login(db_app: DbApp) -> None:
    await db_app.client.post(f"{CUSTOMER}/register", json={"phone": PHONE, "name": "P", "password": PASSWORD})
    resp = await db_app.client.post(f"{CUSTOMER}/login", json={"identifier": PHONE, "password": PASSWORD})
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "ACCOUNT_NOT_VERIFIED"


# ---------------------------------------------------------------- login + lockout
async def test_login_by_phone_and_email(db_app: DbApp) -> None:
    await register_customer(db_app.client, email="priya@example.com")
    assert (await login_customer(db_app.client, PHONE))["access_token"]
    assert (await login_customer(db_app.client, "PRIYA@example.com"))["access_token"]


async def test_wrong_password_is_generic_and_lockout_after_n_failures(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(LOGIN_MAX_FAILURES=3, LOGIN_LOCKOUT_S=600)
    await register_customer(app.client)
    bad = {"identifier": PHONE, "password": "wrong-password-123"}
    first = await app.client.post(f"{CUSTOMER}/login", json=bad)
    assert first.status_code == 401
    assert first.json()["errors"][0]["code"] == "INVALID_CREDENTIALS"
    assert first.headers["www-authenticate"].startswith("Bearer")
    unknown = await app.client.post(f"{CUSTOMER}/login", json={"identifier": "+919999999999", "password": "x"})
    assert unknown.json()["errors"] == first.json()["errors"]  # no account enumeration

    await app.client.post(f"{CUSTOMER}/login", json=bad)
    third = await app.client.post(f"{CUSTOMER}/login", json=bad)
    assert third.status_code == 423
    assert third.json()["errors"][0]["code"] == "ACCOUNT_LOCKED"
    assert int(third.headers["retry-after"]) == 600
    # Even the correct password is refused while locked.
    locked = await app.client.post(f"{CUSTOMER}/login", json={"identifier": PHONE, "password": PASSWORD})
    assert locked.status_code == 423


# ---------------------------------------------------------------- OTP login, attempt cap, throttle
async def test_otp_login(db_app: DbApp) -> None:
    await register_customer(db_app.client, password=None)  # OTP-only account
    assert (await db_app.client.post(f"{CUSTOMER}/otp/request", json={"phone": PHONE})).status_code == 202
    code = await otp_from_mailbox(db_app.client, PHONE)
    resp = await db_app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": code})
    assert resp.status_code == 200
    # Single use.
    again = await db_app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": code})
    assert again.json()["errors"][0]["code"] == "OTP_INVALID"


async def test_otp_attempt_cap_burns_the_code(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(OTP_MAX_ATTEMPTS=3)
    await register_customer(app.client)
    await app.client.post(f"{CUSTOMER}/otp/request", json={"phone": PHONE})
    code = await otp_from_mailbox(app.client, PHONE)
    wrong = "000000" if code != "000000" else "111111"
    statuses = []
    for _ in range(3):
        resp = await app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": wrong})
        statuses.append((resp.status_code, resp.json()["errors"][0]["code"]))
    assert statuses == [(400, "OTP_INVALID"), (400, "OTP_INVALID"), (429, "OTP_ATTEMPTS_EXCEEDED")]
    # The right code no longer works: it was burned (and attempts were persisted despite the 4xx responses).
    late = await app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": code})
    assert late.json()["errors"][0]["code"] == "OTP_INVALID"
    rows = await db_fetch(app.db, "SELECT attempts, consumed_at FROM otp_codes WHERE purpose = 'LOGIN'")
    assert rows[0]["attempts"] == 3 and rows[0]["consumed_at"] is not None


async def test_concurrent_wrong_guesses_cannot_exceed_the_cap(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(OTP_MAX_ATTEMPTS=3)
    await register_customer(app.client)
    await app.client.post(f"{CUSTOMER}/otp/request", json={"phone": PHONE})
    code = await otp_from_mailbox(app.client, PHONE)
    wrong = "000000" if code != "000000" else "111111"
    # SAFETY: FOR UPDATE on the code row serializes the guesses; the counter can never overshoot.
    await asyncio.gather(
        *[app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": wrong}) for _ in range(10)]
    )
    rows = await db_fetch(app.db, "SELECT attempts FROM otp_codes WHERE purpose = 'LOGIN'")
    assert rows[0]["attempts"] == 3


async def test_otp_resend_cooldown_and_no_enumeration(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(OTP_RESEND_COOLDOWN_S=30)
    known = await app.client.post(f"{CUSTOMER}/otp/request", json={"phone": PHONE})
    unknown = await app.client.post(f"{CUSTOMER}/otp/request", json={"phone": "+919999999999"})
    assert known.status_code == unknown.status_code == 202  # same answer for unknown numbers
    again = await app.client.post(f"{CUSTOMER}/otp/request", json={"phone": PHONE})
    assert again.status_code == 429
    assert 0 < int(again.headers["retry-after"]) <= 30


# ---------------------------------------------------------------- refresh rotation + reuse detection
async def test_refresh_rotates_and_reuse_revokes_the_family(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(REFRESH_REUSE_GRACE_S_CUSTOMER=0)
    first = await register_customer(app.client)
    rotated = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    assert rotated.status_code == 200
    second = rotated.json()["data"]
    assert second["refresh_token"] != first["refresh_token"]
    assert second["session_id"] == first["session_id"]  # same family

    # Replay the OLD refresh token (theft scenario).
    reuse = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    assert reuse.status_code == 401
    assert reuse.json()["errors"][0]["code"] == "REFRESH_TOKEN_REUSED"
    # The whole family is dead: the legitimate newer refresh token AND its access token.
    newer = await app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": second["refresh_token"]})
    assert newer.json()["errors"][0]["code"] == "TOKEN_REVOKED"
    me = await app.client.get(f"{CUSTOMER}/me", headers=bearer(second["access_token"]))
    assert me.status_code == 401
    assert me.json()["errors"][0]["code"] == "TOKEN_REVOKED"
    rows = await db_fetch(app.db, "SELECT revoked_at, revoked_reason FROM auth_sessions")
    # One login = one session row; ONE update revoked it (and with it every token of the family).
    assert len(rows) == 1 and rows[0]["revoked_at"] is not None and rows[0]["revoked_reason"] == "REFRESH_REUSE"
    tokens = await db_fetch(app.db, "SELECT used_at, replaced_by FROM refresh_tokens ORDER BY created_at")
    assert len(tokens) == 2 and tokens[0]["replaced_by"] is not None  # rotation chain R1 -> R2


async def test_reuse_inside_grace_window_is_409_and_keeps_the_family(db_app: DbApp) -> None:
    first = await register_customer(db_app.client)  # customer grace defaults to 5 s
    second = (await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})).json()
    race = await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": first["refresh_token"]})
    assert race.status_code == 409
    assert race.json()["errors"][0]["code"] == "REFRESH_TOKEN_ROTATED"
    assert race.json()["data"] is None  # no tokens for the loser
    ok = await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": second["data"]["refresh_token"]})
    assert ok.status_code == 200


@pytest.mark.parametrize(("grace", "loser_status"), [(0, 401), (5, 409)])
async def test_concurrent_refresh_only_one_wins(make_db_app: DbAppFactory, grace: int, loser_status: int) -> None:
    # The strict auth-group IP limit (10/min) would answer 429 before the code under test runs.
    app = await make_db_app(REFRESH_REUSE_GRACE_S_CUSTOMER=grace, RATE_LIMIT_AUTH=100)
    tokens = await register_customer(app.client)
    results = await asyncio.gather(
        *[app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": tokens["refresh_token"]}) for _ in range(10)]
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200] + [loser_status] * 9
    rows = await db_fetch(
        app.db,
        "SELECT count(*) AS n FROM refresh_tokens rt JOIN auth_sessions s ON s.id = rt.session_id "
        "WHERE rt.used_at IS NULL AND s.revoked_at IS NULL",
    )
    # grace 0: the losers' reuse revoked the session; grace 5: the winner's successor token is the only live one.
    assert rows[0]["n"] == (0 if grace == 0 else 1)
    sessions = await db_fetch(app.db, "SELECT count(*) AS n FROM auth_sessions")
    assert sessions[0]["n"] == 1  # one login = one session row, whatever the number of rotations


async def test_access_token_is_not_a_refresh_token(db_app: DbApp) -> None:
    tokens = await register_customer(db_app.client)
    resp = await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": tokens["access_token"]})
    assert resp.status_code == 401 and resp.json()["errors"][0]["code"] == "TOKEN_INVALID"
    me = await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(tokens["refresh_token"]))
    assert me.status_code == 401 and me.json()["errors"][0]["code"] == "TOKEN_INVALID"


# ---------------------------------------------------------------- logout + password changes
async def test_logout_blacklists_access_and_kills_refresh(db_app: DbApp) -> None:
    tokens = await register_customer(db_app.client)
    assert (await db_app.client.post(f"{CUSTOMER}/logout", headers=bearer(tokens["access_token"]))).status_code == 200
    me = await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 401 and me.json()["errors"][0]["code"] == "TOKEN_REVOKED"
    refresh = await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh.json()["errors"][0]["code"] == "TOKEN_REVOKED"


async def test_change_password_kills_other_sessions_and_returns_fresh_pair(db_app: DbApp) -> None:
    phone_session = await register_customer(db_app.client)
    laptop_session = await login_customer(db_app.client)
    resp = await db_app.client.post(
        f"{CUSTOMER}/change-password",
        headers=bearer(laptop_session["access_token"]),
        json={"current_password": PASSWORD, "new_password": "an-even-better-passphrase"},
    )
    assert resp.status_code == 200
    fresh = resp.json()["data"]
    for old in (phone_session, laptop_session):  # token_version bumped: every older token dies
        assert (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(old["access_token"]))).status_code == 401
        bad = await db_app.client.post(f"{CUSTOMER}/refresh", json={"refresh_token": old["refresh_token"]})
        assert bad.status_code == 401
    assert (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(fresh["access_token"]))).status_code == 200
    await login_customer(db_app.client, password="an-even-better-passphrase")


async def test_forgot_and_reset_password(db_app: DbApp) -> None:
    session = await register_customer(db_app.client)
    resp = await db_app.client.post(f"{CUSTOMER}/forgot-password", json={"identifier": PHONE})
    unknown = await db_app.client.post(f"{CUSTOMER}/forgot-password", json={"identifier": "+919999999999"})
    assert resp.status_code == unknown.status_code == 202
    code = await otp_from_mailbox(db_app.client, PHONE)
    reset = await db_app.client.post(
        f"{CUSTOMER}/reset-password",
        json={"identifier": PHONE, "code": code, "new_password": "brand-new-passphrase"},
    )
    assert reset.status_code == 200
    assert (await db_app.client.get(f"{CUSTOMER}/me", headers=bearer(session["access_token"]))).status_code == 401
    await login_customer(db_app.client, password="brand-new-passphrase")
