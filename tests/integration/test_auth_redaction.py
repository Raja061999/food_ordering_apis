"""
Secrets never reach the logs: drive real auth flows with per-query DB logging ON, capture the RENDERED output
(stdout/stderr at the file-descriptor level, i.e. exactly what a log shipper would see) and search it for every
password, OTP and token used.
"""

from __future__ import annotations

import re

import pytest

from tests.conftest import DbAppFactory
from tests.integration.auth_helpers import CUSTOMER, PASSWORD, bearer, otp_from_mailbox

pytestmark = pytest.mark.db
PHONE = "+919876543201"
WRONG_PASSWORD = "definitely-the-wrong-one"


def _occurs(secret: str, output: str) -> bool:
    if secret.isdigit():
        # A 6-digit OTP could collide with timestamp microseconds ("...:11.482913Z"); only count standalone digits.
        return re.search(rf"(?<![\d.]){secret}(?!\d)", output) is not None
    return secret in output


async def test_no_password_otp_or_token_in_rendered_logs(
    make_db_app: DbAppFactory, capfd: pytest.CaptureFixture[str]
) -> None:
    app = await make_db_app(DB_PROFILER_LOG_QUERIES=True, LOG_LEVEL="DEBUG", REFRESH_REUSE_GRACE_S_CUSTOMER=0)
    client = app.client
    secrets: list[str] = [PASSWORD, WRONG_PASSWORD]

    await client.post(f"{CUSTOMER}/register", json={"phone": PHONE, "name": "Priya", "password": PASSWORD})
    code = await otp_from_mailbox(client, PHONE)
    secrets.append(code)
    tokens = (await client.post(f"{CUSTOMER}/register/verify", json={"phone": PHONE, "code": code})).json()["data"]
    await client.post(f"{CUSTOMER}/login", json={"identifier": PHONE, "password": WRONG_PASSWORD})
    login = (await client.post(f"{CUSTOMER}/login", json={"identifier": PHONE, "password": PASSWORD})).json()["data"]
    rotated = (await client.post(f"{CUSTOMER}/refresh", json={"refresh_token": login["refresh_token"]})).json()["data"]
    await client.post(f"{CUSTOMER}/refresh", json={"refresh_token": login["refresh_token"]})  # reuse -> security log
    await client.get(f"{CUSTOMER}/me", headers=bearer(rotated["access_token"]))
    await client.post(f"{CUSTOMER}/logout", headers=bearer(rotated["access_token"]))
    for pair in (tokens, login, rotated):
        secrets += [pair["access_token"], pair["refresh_token"]]
        # Also each JWT's signature alone (a truncated token in a log line would still leak it).
        secrets += [pair["access_token"].rsplit(".", 1)[1], pair["refresh_token"].rsplit(".", 1)[1]]

    captured = capfd.readouterr()
    output = captured.out + captured.err
    # The test only means something if the interesting lines were actually logged.
    for expected in (
        "security.login_failed",
        "security.refresh_token_reused",
        "otp.issued",
        "db.query",
        "notification.sent",
        '"route":"/api/v1/customer/auth/login"',
    ):
        assert expected in output, f"expected log line missing: {expected}"
    leaked = [s[:12] + "..." for s in secrets if _occurs(s, output)]
    assert leaked == [], f"secrets found in logs: {leaked}"
