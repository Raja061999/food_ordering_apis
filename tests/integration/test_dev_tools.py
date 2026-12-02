"""/debug/otp-mailbox exists only in dev/test with the mock provider; prod refuses the mock provider at startup."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.conftest import ClientFactory, make_settings

PROD = {
    "ENV": "prod",
    "FORCE_HTTPS": True,
    "DEBUG_ROUTES_ENABLED": False,
    "ALLOWED_HOSTS": ["testserver"],
    "ARGON2_MEMORY_KIB": 19456,
    "METRICS_TOKEN": "m" * 32,
}


async def test_mailbox_route_available_in_test_with_mock(make_client: ClientFactory) -> None:
    client = await make_client()
    resp = await client.get("/debug/otp-mailbox", params={"destination": "+919876543201"})
    assert resp.status_code == 404  # route exists; mailbox empty
    assert resp.json()["errors"][0]["code"] == "NOT_FOUND"
    assert resp.json()["message"].startswith("No message")


@pytest.mark.parametrize(
    "overrides",
    [
        {"ENV": "staging", "NOTIFICATION_PROVIDER": "mock"},  # mock provider, but not dev/test
        {"ENV": "test", "NOTIFICATION_PROVIDER": "noop"},  # dev/test, but not the mock provider
        {**PROD, "NOTIFICATION_PROVIDER": "noop", "PAYMENT_GATEWAY": "disabled"},  # a valid production config
    ],
    ids=["staging-mock", "test-noop", "prod"],
)
async def test_mailbox_route_absent_otherwise(make_client: ClientFactory, overrides: dict[str, object]) -> None:
    client = await make_client(**overrides)
    resp = await client.get("https://testserver/debug/otp-mailbox", params={"destination": "+919876543201"})
    assert resp.status_code == 404
    assert resp.json()["message"] == "The requested resource was not found."  # router 404, not our handler


def test_prod_config_with_mock_provider_fails_startup() -> None:
    with pytest.raises(ValidationError, match="NOTIFICATION_PROVIDER=mock"):
        make_settings(**PROD, NOTIFICATION_PROVIDER="mock")
