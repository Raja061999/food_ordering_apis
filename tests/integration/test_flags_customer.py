"""Customer flag endpoint: client-visible flags only, by public alias, booleans only, stable order; subject = customer
(login) or X-Device-Id (anonymous), default without either; nothing internal ever leaks (keys, rollout values, rules,
reason codes, buckets), including in error responses and headers."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.common.static_data.feature_flags import REGISTRY, FlagKey, FlagReason
from tests.conftest import DbApp, DbAppFactory
from tests.integration.coupon_support import customer, sql

pytestmark = pytest.mark.db
URL = "/api/v1/customer/feature-flags"
STRIP = FlagKey.CHECKOUT_PROMO_STRIP.value
ALIAS = "show_offers_banner"
ODD_BPS = 4321  # a distinctive rollout value to scan for
SECRET_SUBJECT = "allowlisted-subject-7f3a"


async def configure(app: DbApp, key: str, *, bps: int, visible: bool = True, rules: list[Any] | None = None) -> None:
    await sql(
        app.db,
        "INSERT INTO feature_flags (id, key, description, enabled, kill_switch, rollout_bps, rules, client_visible) "
        "VALUES (gen_random_uuid(), $1, 'internal description', true, false, $2, CAST($3 AS jsonb), $4) "
        "ON CONFLICT (key) DO UPDATE SET rollout_bps = EXCLUDED.rollout_bps, rules = EXCLUDED.rules, "
        "client_visible = EXCLUDED.client_visible",
        key,
        bps,
        json.dumps(rules or []),
        visible,
    )


async def booted(make_db_app: DbAppFactory, **overrides: Any) -> DbApp:
    """Configure first, then boot: the app's first snapshot load sees the rows (no refresh timing in the test)."""
    return await make_db_app(**overrides)


def flags_of(resp: httpx.Response) -> dict[str, bool]:
    assert resp.status_code == 200, resp.text
    data: dict[str, bool] = resp.json()["data"]["flags"]
    return data


async def test_aliases_only_values_only_stable_order_and_cache_headers(make_db_app: DbAppFactory) -> None:
    probe = await make_db_app()
    await configure(probe, STRIP, bps=10_000)
    await configure(probe, FlagKey.COUPON_ROUNDING_V2.value, bps=10_000)  # not client_visible: never listed
    await configure(probe, "legacy.unregistered", bps=10_000)
    app = await booted(make_db_app)
    resp = await app.client.get(URL, headers={"X-Device-Id": "device-0123456789abcdef"})
    assert flags_of(resp) == {ALIAS: True}
    assert list(resp.json()["data"]) == ["flags"]
    assert resp.headers["Cache-Control"] == "private, max-age=60"
    assert "X-Device-Id" in resp.headers["Vary"] and "Authorization" in resp.headers["Vary"]


async def test_subjects_device_customer_and_none(make_db_app: DbAppFactory) -> None:
    probe = await make_db_app()
    h, customer_id = await customer(probe)
    await configure(probe, STRIP, bps=0, rules=[{"type": "allowlist", "subject_ids": [str(customer_id)]}])
    app = await booted(make_db_app)
    assert flags_of(await app.client.get(URL, headers=h)) == {ALIAS: True}  # bucketed on the customer id
    anon = flags_of(await app.client.get(URL, headers={"X-Device-Id": "device-0123456789abcdef"}))
    assert anon == {ALIAS: False}

    await configure(probe, STRIP, bps=10_000)
    app = await booted(make_db_app)
    no_subject = flags_of(await app.client.get(URL))
    assert no_subject == {ALIAS: REGISTRY[FlagKey.CHECKOUT_PROMO_STRIP].default}  # 100 % but no subject: default
    device = {"X-Device-Id": "device-0123456789abcdef"}
    for _ in range(5):  # the same device always gets the same value
        assert flags_of(await app.client.get(URL, headers=device)) == {ALIAS: True}


async def test_hidden_flag_is_omitted_not_false(make_db_app: DbAppFactory) -> None:
    probe = await make_db_app()
    await configure(probe, STRIP, bps=10_000, visible=False)
    app = await booted(make_db_app)
    assert flags_of(await app.client.get(URL, headers={"X-Device-Id": "device-0123456789abcdef"})) == {}


async def test_nothing_internal_leaks_in_success_errors_or_headers(make_db_app: DbAppFactory) -> None:
    probe = await make_db_app()
    rules = [{"type": "allowlist", "subject_ids": [SECRET_SUBJECT]}, {"type": "audience", "audiences": ["customer"]}]
    await configure(probe, STRIP, bps=ODD_BPS, rules=rules)
    await configure(probe, FlagKey.COUPON_ROUNDING_V2.value, bps=ODD_BPS)
    app = await booted(make_db_app, RATE_LIMIT_DEFAULT=6)

    responses = [
        await app.client.get(URL, headers={"X-Device-Id": "device-0123456789abcdef"}),
        await app.client.get(URL, headers={"X-Device-Id": SECRET_SUBJECT}),  # allowlisted subject: still just a bool
        await app.client.get(URL),
        await app.client.get(URL, headers={"X-Device-Id": "short"}),  # 422
        await app.client.get(URL, headers={"Authorization": "Bearer not-a-token"}),  # 401
        await app.client.get(URL, params={"outlet_id": "not-a-uuid"}),  # 422
    ]
    while (last := await app.client.get(URL)).status_code != 429:  # rate limited
        responses.append(last)
    responses.append(last)
    assert {r.status_code for r in responses} >= {200, 401, 422, 429}

    forbidden = {
        *(k.value for k in FlagKey),
        *(part for k in FlagKey for part in k.value.split(".")),
        *(f'"{r.value}"' for r in FlagReason),  # as a JSON token (the envelope legitimately says VALIDATION_ERROR)
        str(ODD_BPS),
        "43.21",
        "rollout",
        "bucket",
        "allowlist",
        "audience",
        "internal description",
        "rules",
    }
    for resp in responses:
        text = resp.text + json.dumps(dict(resp.headers))
        leaks = sorted(word for word in forbidden if word in text)
        assert leaks == [], (resp.status_code, leaks, resp.text[:300])
    ok = [r for r in responses if r.status_code == 200]
    assert all(set(r.json()["data"]["flags"]) == {ALIAS} for r in ok)
    assert all(isinstance(v, bool) for r in ok for v in r.json()["data"]["flags"].values())
