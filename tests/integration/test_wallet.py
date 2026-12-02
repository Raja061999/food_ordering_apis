"""
The wallet through the API (6b, ADR 0028), payments on the mock simulation:
  top-ups: 202 + pay_url, idempotent, limits; paid -> credited exactly once through the payments consumer; declined ->
  FAILED; paid AFTER the decline -> credited anyway (capture wins); expired -> the provider is asked (unpaid ->
  EXPIRED, paid -> credited); provider down -> 503 stored, nothing charged; IDOR.
  adjustments: maker-checker (requester != approver, also in the DB), permissions, stale / decided, insufficient debit,
  every write audited.
  the verifier detects injected corruption; an account with a balance cannot be deleted.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.messaging.base_consumer import Outcome
from app.modules.payments.dependencies import build_gateway
from app.modules.wallet.reconciliation import verify_ledger
from app.modules.wallet.topups import reconcile_topups
from tests.conftest import ADMIN_ORIGIN, DbApp, DbAppFactory, make_settings
from tests.integration.auth_helpers import PASSWORD, login_admin, seed_admin
from tests.integration.cart_support import PROFILE, db_rows, db_val
from tests.integration.coupon_support import ADMIN, CUSTOMER, customer, sql
from tests.integration.payment_support import deliver, gateway_control, pay, payments_consumer, pending_events

pytestmark = pytest.mark.db
WALLET = f"{CUSTOMER}/wallet"


@dataclass
class W:
    app: DbApp
    headers: dict[str, str]
    customer_id: uuid.UUID

    async def topup(self, amount: int, key: str = "topup-key-0001") -> Any:
        return await self.app.client.post(
            f"{WALLET}/topups", headers={**self.headers, "Idempotency-Key": key}, json={"amount_paise": amount}
        )

    async def balance(self) -> int:
        resp = await self.app.client.get(WALLET, headers=self.headers)
        assert resp.status_code == 200, resp.text
        return int(resp.json()["data"]["balance_paise"])


@pytest.fixture
async def w(make_db_app: DbAppFactory) -> AsyncIterator[W]:
    app = await make_db_app(RATE_LIMIT_AUTH=1000)
    h, cid = await customer(app)
    yield W(app, h, cid)


def ref(resp: Any) -> str:
    return str(resp.json()["data"]["payment"]["pay_url"]).rstrip("/").rsplit("/", 1)[-1]


async def consume(app: DbApp) -> list[Outcome]:
    async with payments_consumer(app) as consumer:
        return await deliver(consumer)


async def ledger_problems(app: DbApp) -> list[tuple[str, str]]:
    engine = create_async_engine(app.db.admin_url)
    try:
        async with build_session_factory(engine)() as session:
            return [(p.check, p.ref) for p in await verify_ledger(session)]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- top-ups
async def test_topup_paid_is_credited_exactly_once(w: W) -> None:
    first = await w.topup(50_000)
    assert first.status_code == 202, first.text
    data = first.json()["data"]
    assert (data["status"], data["amount_paise"], data["payment"]["status"]) == ("PENDING", 50_000, "PENDING")
    again = await w.topup(50_000)
    assert (again.status_code, again.json()) == (202, first.json())  # same key + amount: the stored answer
    other = await w.topup(60_000)
    assert other.status_code == 409 and other.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await db_val(w.app.db, "SELECT count(*) FROM payment_intents WHERE purpose = 'TOPUP'") == 1

    await pay(w.app, ref(first))
    async with payments_consumer(w.app) as consumer:
        rows = list(await pending_events(consumer))
        assert await deliver(consumer, [*rows, *rows]) == [Outcome.PROCESSED, Outcome.DUPLICATE]
    assert await w.balance() == 50_000
    detail = (await w.app.client.get(f"{WALLET}/topups/{data['topup_id']}", headers=w.headers)).json()["data"]
    assert detail["status"] == "CREDITED" and detail["payment"]["status"] == "CAPTURED"
    view = (await w.app.client.get(WALLET, headers=w.headers)).json()["data"]
    assert [(m["kind"], m["amount_paise"]) for m in view["movements"]] == [("TOPUP", 50_000)]
    assert await ledger_problems(w.app) == []


async def test_topup_bounds_and_limit(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_AUTH=1000, WALLET_MAX_BALANCE_PAISE=100_000)
    h, cid = await customer(app)
    t = W(app, h, cid)
    assert (await t.topup(5)).status_code == 422  # below WALLET_TOPUP_MIN_PAISE
    assert (await t.topup(600_000, key="topup-key-0002")).status_code == 422  # above the single top-up max
    over = await t.topup(100_001, key="topup-key-0003")
    assert over.status_code == 422 and over.json()["errors"][0]["code"] == "WALLET_LIMIT_EXCEEDED"
    no_key = await app.client.post(f"{WALLET}/topups", headers=h, json={"amount_paise": 50_000})
    assert no_key.status_code == 422


async def test_declined_then_paid_on_the_page_is_still_credited(w: W) -> None:
    resp = await w.topup(30_000)
    await pay(w.app, ref(resp), "fail")
    assert await consume(w.app) == [Outcome.PROCESSED]
    topup_id = resp.json()["data"]["topup_id"]
    detail = (await w.app.client.get(f"{WALLET}/topups/{topup_id}", headers=w.headers)).json()["data"]
    assert detail["status"] == "FAILED" and await w.balance() == 0
    await pay(w.app, ref(resp), "succeed")  # the customer retries on the provider's page and pays
    assert await consume(w.app) == [Outcome.PROCESSED]
    assert await w.balance() == 30_000  # capture wins: money that arrived is credited, never lost
    assert await ledger_problems(w.app) == []


@pytest.mark.parametrize("paid", [False, True], ids=["never_paid", "paid_notification_lost"])
async def test_expired_topup_asks_the_provider_first(w: W, paid: bool) -> None:
    resp = await w.topup(20_000)
    if paid:  # paid at the provider, but our notification is lost: change the mock's ledger only
        await sql(w.app.db, "UPDATE mock_gateway_payments SET status = 'CAPTURED'")
    await sql(w.app.db, "UPDATE wallet_topups SET expires_at = now() - interval '1 second'")
    settings = make_settings(DATABASE_URL=w.app.db.app_url)
    engine = create_async_engine(w.app.db.app_url)
    gateway = build_gateway(settings)
    try:
        counts = await reconcile_topups(build_session_factory(engine), settings, gateway)
    finally:
        await gateway.aclose()
        await engine.dispose()
    topup_id = resp.json()["data"]["topup_id"]
    detail = (await w.app.client.get(f"{WALLET}/topups/{topup_id}", headers=w.headers)).json()["data"]
    if paid:
        assert counts["credited"] == 1 and detail["status"] == "CREDITED" and await w.balance() == 20_000
    else:
        assert counts["expired"] == 1 and detail["status"] == "EXPIRED" and await w.balance() == 0
        assert await db_val(w.app.db, "SELECT status FROM mock_gateway_payments") == "VOIDED"


async def test_provider_down_fails_the_topup_and_stores_503(w: W) -> None:
    await gateway_control(w.app, down=True)
    resp = await w.topup(20_000)
    assert resp.status_code == 503 and resp.json()["errors"][0]["code"] == "PAYMENT_GATEWAY_UNAVAILABLE"
    again = await w.topup(20_000)
    assert (again.status_code, again.json()["errors"]) == (503, resp.json()["errors"])  # the stored answer
    assert await db_val(w.app.db, "SELECT status FROM wallet_topups") == "FAILED"
    await gateway_control(w.app, down=False)


async def test_topups_and_wallets_are_private(w: W) -> None:
    resp = await w.topup(20_000)
    h2, _ = await customer(w.app, phone="+919876543209")
    topup_id = resp.json()["data"]["topup_id"]
    assert (await w.app.client.get(f"{WALLET}/topups/{topup_id}", headers=h2)).status_code == 404
    assert (await w.app.client.get(WALLET, headers=h2)).json()["data"]["balance_paise"] == 0


# ---------------------------------------------------------------- adjustments (maker-checker)
async def staff(app: DbApp, email: str, role: str) -> dict[str, str]:
    await seed_admin(app.db, email, roles=[role])
    tokens = await login_admin(app.client, email, PASSWORD)
    return {"Authorization": f"Bearer {tokens['access_token']}", "Origin": ADMIN_ORIGIN}


async def test_adjustments_need_a_second_person(w: W) -> None:
    maker = await staff(w.app, "maker@example.com", "ADMIN")
    checker = await staff(w.app, "checker@example.com", "ACCOUNTANT")
    support = await staff(w.app, "support@example.com", "SUPPORT_AGENT")
    url = f"{ADMIN}/wallets/{w.customer_id}/adjustments"
    denied = await w.app.client.post(url, headers=support, json={"amount_paise": 1000, "reason": "goodwill credit"})
    assert denied.status_code == 403  # SUPPORT_AGENT: wallet:read only
    req = await w.app.client.post(url, headers=maker, json={"amount_paise": 15_000, "reason": "goodwill credit"})
    assert req.status_code == 201, req.text
    adj = req.json()["data"]
    assert adj["status"] == "REQUESTED" and await w.balance() == 0  # nothing moves before approval
    decide = f"{ADMIN}/wallets/adjustments/{adj['id']}"
    own = await w.app.client.post(f"{decide}/approve", headers=maker, json={"version": adj["version"]})
    assert own.status_code == 403 and own.json()["errors"][0]["code"] == "ADJUSTMENT_SELF_APPROVAL"
    by_support = await w.app.client.post(f"{decide}/approve", headers=support, json={"version": adj["version"]})
    assert by_support.status_code == 403
    stale = await w.app.client.post(f"{decide}/approve", headers=checker, json={"version": adj["version"] + 5})
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    ok = await w.app.client.post(f"{decide}/approve", headers=checker, json={"version": adj["version"]})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["status"] == "APPROVED" and await w.balance() == 15_000
    version = ok.json()["data"]["version"]
    twice = await w.app.client.post(f"{decide}/approve", headers=checker, json={"version": version})
    assert twice.status_code == 409 and twice.json()["errors"][0]["code"] == "ADJUSTMENT_NOT_PENDING"
    assert await w.balance() == 15_000  # approved once, posted once

    body = {"amount_paise": -20_000, "reason": "chargeback"}
    debit = (await w.app.client.post(url, headers=maker, json=body)).json()["data"]
    decide = f"{ADMIN}/wallets/adjustments/{debit['id']}"
    short = await w.app.client.post(f"{decide}/approve", headers=checker, json={"version": debit["version"]})
    assert short.status_code == 409 and short.json()["errors"][0]["code"] == "INSUFFICIENT_WALLET_BALANCE"
    rejected = await w.app.client.post(f"{decide}/reject", headers=checker, json={"version": debit["version"]})
    assert rejected.status_code == 200 and rejected.json()["data"]["status"] == "REJECTED"
    rows = await db_rows(w.app.db, "SELECT action FROM audit_logs WHERE action LIKE 'wallet.%' ORDER BY created_at")
    assert [r["action"] for r in rows] == [
        "wallet.adjustment.request",
        "wallet.adjustment.approve",
        "wallet.adjustment.request",
        "wallet.adjustment.reject",
    ]
    view = await w.app.client.get(f"{ADMIN}/wallets/{w.customer_id}", headers=support)  # wallet:read
    assert view.status_code == 200 and view.json()["data"]["balance_paise"] == 15_000
    conn = await asyncpg.connect(w.app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:  # four eyes in the DATABASE too
        with pytest.raises(asyncpg.CheckViolationError, match="four_eyes"):
            await conn.execute("UPDATE wallet_adjustments SET decided_by = requested_by")
    finally:
        await conn.close()
    assert await ledger_problems(w.app) == []


# ---------------------------------------------------------------- verifier + deletion
async def test_verifier_detects_injected_corruption(w: W) -> None:
    resp = await w.topup(40_000)
    await pay(w.app, ref(resp))
    assert await consume(w.app) == [Outcome.PROCESSED]
    assert await ledger_problems(w.app) == []
    await sql(w.app.db, "UPDATE wallet_accounts SET balance_paise = balance_paise + 1 WHERE kind = 'CUSTOMER'")
    assert [c for c, _ in await ledger_problems(w.app)] == ["ACCOUNT_BALANCE"]
    await sql(w.app.db, "UPDATE wallet_accounts SET balance_paise = balance_paise - 1 WHERE kind = 'CUSTOMER'")
    await sql(w.app.db, "UPDATE wallet_topups SET amount_paise = amount_paise + 1")
    assert [c for c, _ in await ledger_problems(w.app)] == ["TOPUP_CREDIT"]
    await sql(w.app.db, "UPDATE wallet_topups SET amount_paise = amount_paise - 1")
    assert await ledger_problems(w.app) == []


async def test_an_account_with_a_wallet_balance_cannot_be_deleted(w: W) -> None:
    resp = await w.topup(20_000)
    await pay(w.app, ref(resp))
    assert await consume(w.app) == [Outcome.PROCESSED]
    gone = await w.app.client.request("DELETE", PROFILE, headers=w.headers, json={"password": PASSWORD})
    assert gone.status_code == 409 and gone.json()["errors"][0]["code"] == "ACCOUNT_DELETION_BLOCKED"
