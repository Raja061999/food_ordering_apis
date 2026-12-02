"""Per-user rate-limit dimension: only VERIFIED tokens create a user key; users behind one IP get separate budgets."""

from __future__ import annotations

from app.common.ids import uuid7
from app.common.static_data.auth import TokenType
from app.core.security.jwt import TokenService
from app.core.surfaces import Surface
from tests.conftest import ClientFactory, make_settings

PATH = "/api/v1/customer/not-a-route"  # 404s are fine: the limiter runs before routing


def _token(tokens: TokenService) -> str:
    return tokens.issue(
        audience=Surface.CUSTOMER,
        typ=TokenType.ACCESS,
        subject_id=uuid7(),
        session_id=uuid7(),
        token_version=1,
        ttl_s=60,
    ).token


async def test_each_user_has_its_own_budget_behind_one_ip(make_client: ClientFactory) -> None:
    client = await make_client(RATE_LIMIT_USER=2, RATE_LIMIT_DEFAULT=100)
    tokens = TokenService(make_settings())
    alice, bob = _token(tokens), _token(tokens)
    alice_statuses = [
        (await client.get(PATH, headers={"Authorization": f"Bearer {alice}"})).status_code for _ in range(3)
    ]
    assert alice_statuses == [404, 404, 429]
    assert (await client.get(PATH, headers={"Authorization": f"Bearer {bob}"})).status_code == 404


async def test_ip_budget_still_applies_to_authenticated_users(make_client: ClientFactory) -> None:
    client = await make_client(RATE_LIMIT_USER=100, RATE_LIMIT_DEFAULT=2)
    tokens = TokenService(make_settings())
    statuses = [
        (await client.get(PATH, headers={"Authorization": f"Bearer {_token(tokens)}"})).status_code for _ in range(3)
    ]
    assert statuses == [404, 404, 429]  # different users, same IP


async def test_forged_token_cannot_burn_a_victims_budget(make_client: ClientFactory) -> None:
    client = await make_client(RATE_LIMIT_USER=1, RATE_LIMIT_DEFAULT=100)
    tokens = TokenService(make_settings())
    victim = _token(tokens)
    header, payload, _ = victim.split(".")
    forged = f"{header}.{payload}.invalidsignature"
    for _ in range(3):  # unverifiable -> IP-only, never counted against the victim
        await client.get(PATH, headers={"Authorization": f"Bearer {forged}"})
    assert (await client.get(PATH, headers={"Authorization": f"Bearer {victim}"})).status_code == 404
