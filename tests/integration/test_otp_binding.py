"""OTP HMAC binds key_id + purpose + destination: no cross-purpose use (even with a tampered row); rotation works."""

from __future__ import annotations

import json

import pytest
from prometheus_client import REGISTRY

from tests.conftest import DbAppFactory
from tests.integration.auth_helpers import CUSTOMER, PASSWORD, bearer, db_fetch, otp_from_mailbox

pytestmark = pytest.mark.db
PHONE = "+919876543201"
KEYS = {"p1": "p" * 40, "p0": "q" * 40}


async def _register(app_factory: DbAppFactory, **settings: object) -> tuple[object, str]:
    app = await app_factory(**settings)
    resp = await app.client.post(f"{CUSTOMER}/register", json={"phone": PHONE, "name": "P", "password": PASSWORD})
    assert resp.status_code == 202
    return app, await otp_from_mailbox(app.client, PHONE)


async def test_otp_for_one_purpose_fails_for_another(make_db_app: DbAppFactory) -> None:
    app, code = await _register(make_db_app)
    # A REGISTER code used for LOGIN: no LOGIN code exists for this phone.
    resp = await app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": code})  # type: ignore[attr-defined]
    assert resp.json()["errors"][0]["code"] == "OTP_INVALID"


async def test_tampered_purpose_column_does_not_help(make_db_app: DbAppFactory) -> None:
    app, code = await _register(make_db_app)
    # Attacker with DB write access relabels the REGISTER row as a LOGIN row: the HMAC still binds REGISTER.
    await db_fetch(app.db, "UPDATE otp_codes SET purpose = 'LOGIN'")  # type: ignore[attr-defined]
    resp = await app.client.post(f"{CUSTOMER}/login/otp", json={"phone": PHONE, "code": code})  # type: ignore[attr-defined]
    assert resp.json()["errors"][0]["code"] == "OTP_INVALID"
    rows = await db_fetch(app.db, "SELECT attempts, key_id FROM otp_codes")  # type: ignore[attr-defined]
    assert rows[0]["attempts"] == 1 and rows[0]["key_id"] == "p1"


async def test_key_rotation_keeps_inflight_codes_until_key_removed(make_db_app: DbAppFactory) -> None:
    _, code = await _register(make_db_app, OTP_PEPPER_KEYS=json.dumps(KEYS), OTP_PEPPER_ACTIVE_ID="p1")
    # Rotate: p0 becomes active, p1 is still configured -> the in-flight code verifies.
    rotated = await make_db_app(OTP_PEPPER_KEYS=json.dumps(KEYS), OTP_PEPPER_ACTIVE_ID="p0")
    resp = await rotated.client.post(f"{CUSTOMER}/register/verify", json={"phone": PHONE, "code": code})
    assert resp.status_code == 200, resp.text


async def test_removed_key_invalidates_its_codes(make_db_app: DbAppFactory) -> None:
    _, code = await _register(make_db_app, OTP_PEPPER_KEYS=json.dumps(KEYS), OTP_PEPPER_ACTIVE_ID="p1")
    only_p0 = await make_db_app(OTP_PEPPER_KEYS=json.dumps({"p0": KEYS["p0"]}), OTP_PEPPER_ACTIVE_ID="p0")
    resp = await only_p0.client.post(f"{CUSTOMER}/register/verify", json={"phone": PHONE, "code": code})
    assert resp.json()["errors"][0]["code"] == "OTP_INVALID"


async def test_mirror_failure_increments_metric(make_db_app: DbAppFactory) -> None:
    app = await make_db_app()
    resp = await app.client.post(f"{CUSTOMER}/register", json={"phone": PHONE, "name": "P", "password": PASSWORD})
    code = await otp_from_mailbox(app.client, PHONE)
    tokens = (await app.client.post(f"{CUSTOMER}/register/verify", json={"phone": PHONE, "code": code})).json()["data"]
    before = REGISTRY.get_sample_value("revocation_mirror_failures_total", {"operation": "revoke_session"}) or 0.0
    app.redis_server.connected = False
    resp = await app.client.post(f"{CUSTOMER}/logout", headers=bearer(tokens["access_token"]))
    assert resp.status_code == 200  # committed in Postgres; mirror failure is reported, not fatal
    after = REGISTRY.get_sample_value("revocation_mirror_failures_total", {"operation": "revoke_session"})
    assert after == before + 1
