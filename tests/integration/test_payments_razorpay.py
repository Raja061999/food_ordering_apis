"""
Razorpay end to end (6a, ADR 0026) on Postgres: the API talks HTTP to the fake Razorpay on a real local port (the
app is in the local family with TEST keys, Razorpay's sandbox mode). ONLINE checkout -> a Razorpay order; the
customer pays; the SIGNED webhook (current or previous secret) -> outbox -> consumer -> the order is placed; replays,
bad signatures, stale and malformed events are refused before anything is written; the Checkout verify endpoint
(signature + asking the provider); refunds through Razorpay, settled by its answer or its refund webhook; the admin
verify after a lost webhook.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.messaging.base_consumer import Outcome
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.refunds import run_refunds
from tests.conftest import ADMIN_ORIGIN, DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import CHECKOUT, Buyer, buyer, checkout, ready_shop
from tests.integration.coupon_support import ADMIN, CUSTOMER, Shop
from tests.integration.order_change_support import Placed, cancel, detail, modify
from tests.integration.payment_support import deliver, payments_consumer
from tests.integration.razorpay_fake import KEY_ID, KEY_SECRET, WEBHOOK_SECRETS, FakeRazorpay, serve

pytestmark = pytest.mark.db
WEBHOOK = "/webhooks/payments/razorpay"
VERIFY = f"{CUSTOMER}/payments/razorpay/verify"


@dataclass
class Rzp:
    app: DbApp
    fake: FakeRazorpay
    settings: dict[str, Any]

    async def webhook(self, event: str, key: str, entity: dict[str, Any], **kw: Any) -> Any:
        body, headers = self.fake.webhook(event, key, entity, **kw)
        return await self.app.client.post(WEBHOOK, content=body, headers=headers)


@pytest.fixture
async def rzp(make_db_app: DbAppFactory) -> AsyncIterator[Rzp]:
    fake = FakeRazorpay()
    async with serve(fake) as base:
        settings = {
            "PAYMENT_GATEWAY": "razorpay",
            "RAZORPAY_KEY_ID": KEY_ID,
            "RAZORPAY_KEY_SECRET": KEY_SECRET,
            "RAZORPAY_WEBHOOK_SECRETS": json.dumps(WEBHOOK_SECRETS),
            "RAZORPAY_API_BASE": base,
            "RATE_LIMIT_AUTH": 1000,
        }
        yield Rzp(await make_db_app(**settings), fake, settings)


async def start(r: Rzp, phone: str = "+919876543201", shop: Shop | None = None) -> tuple[Shop, Buyer, dict[str, Any]]:
    s = shop or await ready_shop(r.app)
    b = await buyer(r.app, s, phone, (s.biryani_small, 1), (s.cola, 1))
    resp = await checkout(r.app, b, f"key-rzp-{phone[-4:]}", method="ONLINE")
    assert resp.status_code == 202, resp.text
    return s, b, resp.json()["data"]


def order_ref(pending: dict[str, Any]) -> str:
    return str(pending["payment"]["pay_url"]).split("order_id=")[1]


async def consume(r: Rzp) -> list[Outcome]:
    async with payments_consumer(r.app) as consumer:
        return await deliver(consumer)


async def test_signed_webhook_places_the_order_and_replays_are_acknowledged_once(rzp: Rzp) -> None:
    _, b, pending = await start(rzp)
    ref = order_ref(pending)
    assert ref in rzp.fake.orders and rzp.fake.orders[ref]["amount"] == pending["payment"]["amount_paise"]
    assert await db_val(rzp.app.db, "SELECT gateway FROM payment_intents") == "razorpay"
    payment = rzp.fake.pay(ref)
    body, headers = rzp.fake.webhook("payment.captured", "payment", payment)
    first = await rzp.app.client.post(WEBHOOK, content=body, headers=headers)
    assert (first.status_code, first.json()["data"]["outcome"]) == (200, "accepted"), first.text
    again = await rzp.app.client.post(WEBHOOK, content=body, headers=headers)  # the provider retries
    assert (again.status_code, again.json()["data"]["outcome"]) == (200, "duplicate")
    assert await db_val(rzp.app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'PaymentCaptured'") == 1
    assert await consume(rzp) == [Outcome.PROCESSED]
    state = (await rzp.app.client.get(f"{CHECKOUT}/{pending['saga_id']}", headers=b.headers)).json()["data"]
    assert state["state"] == "COMPLETED" and state["order_id"]
    order = (await db_rows(rzp.app.db, "SELECT payment_method, payment_status, captured_paise FROM orders"))[0]
    assert (order["payment_method"], order["payment_status"]) == ("ONLINE", "CAPTURED")
    assert order["captured_paise"] == pending["payment"]["amount_paise"]


@pytest.mark.parametrize("case", ["bad_signature", "retired_secret", "previous_secret", "too_old", "no_event_id"])
async def test_webhooks_are_verified_before_anything_is_written(rzp: Rzp, case: str) -> None:
    _, _, pending = await start(rzp)
    payment = rzp.fake.pay(order_ref(pending))
    secret = {"retired_secret": "whsec-retired", "previous_secret": WEBHOOK_SECRETS[1]}.get(case)
    body, headers = rzp.fake.webhook(
        "payment.captured", "payment", payment, secret=secret, age_s=3 * 86_400 if case == "too_old" else 0
    )
    if case == "bad_signature":
        headers["X-Razorpay-Signature"] = "0" * 64
    if case == "no_event_id":
        headers.pop("X-Razorpay-Event-Id")
    resp = await rzp.app.client.post(WEBHOOK, content=body, headers=headers)
    expected = {
        "bad_signature": (401, "WEBHOOK_SIGNATURE_INVALID"),
        "retired_secret": (401, "WEBHOOK_SIGNATURE_INVALID"),
        "previous_secret": (200, None),  # rotation: the old secret still verifies
        "too_old": (400, "WEBHOOK_REJECTED"),
        "no_event_id": (400, "WEBHOOK_REJECTED"),
    }[case]
    assert resp.status_code == expected[0], resp.text
    events = await db_val(rzp.app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'PaymentCaptured'")
    seen = await db_val(rzp.app.db, "SELECT count(*) FROM payment_webhook_events")
    if expected[1] is None:
        assert (events, seen) == (1, 1)
    else:
        assert resp.json()["errors"][0]["code"] == expected[1] and (events, seen) == (0, 0)


async def test_checkout_verify_checks_the_signature_and_asks_the_provider(rzp: Rzp) -> None:
    s, b, pending = await start(rzp)
    ref = order_ref(pending)
    payment = rzp.fake.pay(ref)
    good = {
        "saga_id": pending["saga_id"],
        "razorpay_order_id": ref,
        "razorpay_payment_id": payment["id"],
        "razorpay_signature": FakeRazorpay.checkout_signature(ref, payment["id"]),
    }
    bad = await rzp.app.client.post(VERIFY, headers=b.headers, json={**good, "razorpay_signature": "f" * 64})
    assert bad.status_code == 400 and bad.json()["errors"][0]["code"] == "PAYMENT_SIGNATURE_INVALID"
    other = await buyer(rzp.app, s, "+919876543202", (s.cola, 1))
    assert (await rzp.app.client.post(VERIFY, headers=other.headers, json=good)).status_code == 404  # IDOR
    ok = await rzp.app.client.post(VERIFY, headers=b.headers, json=good)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"] == {"saga_id": pending["saga_id"], "provider_status": "CAPTURED", "capture_recorded": True}
    assert await consume(rzp) == [Outcome.PROCESSED]
    late_hook = await rzp.webhook("payment.captured", "payment", payment)  # the webhook arrives too
    assert late_hook.status_code == 200
    assert await consume(rzp) == [Outcome.PROCESSED]  # applied, changes nothing: still ONE order
    assert await db_val(rzp.app.db, "SELECT count(*) FROM orders") == 1


async def test_unpaid_signature_is_not_enough(rzp: Rzp) -> None:
    _, b, pending = await start(rzp)
    ref = order_ref(pending)
    forged = {  # a correct signature over a payment id that never captured anything
        "saga_id": pending["saga_id"],
        "razorpay_order_id": ref,
        "razorpay_payment_id": "pay_never",
        "razorpay_signature": FakeRazorpay.checkout_signature(ref, "pay_never"),
    }
    resp = await rzp.app.client.post(VERIFY, headers=b.headers, json=forged)
    assert resp.status_code == 200 and resp.json()["data"]["capture_recorded"] is False  # the provider decides
    assert await db_val(rzp.app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'PaymentCaptured'") == 0


async def placed_via_webhook(rzp: Rzp) -> Placed:
    s, b, pending = await start(rzp)
    payment = rzp.fake.pay(order_ref(pending))
    assert (await rzp.webhook("payment.captured", "payment", payment)).status_code == 200
    assert await consume(rzp) == [Outcome.PROCESSED]
    order_id = str(await db_val(rzp.app.db, "SELECT id FROM orders"))
    return Placed(s, b, order_id, await detail(rzp.app, b, order_id))


async def refunds_job(rzp: Rzp) -> Any:
    engine = create_async_engine(rzp.app.db.app_url)
    settings = make_settings(DATABASE_URL=rzp.app.db.app_url, **rzp.settings)
    gateway = build_gateway(settings)
    try:
        return await run_refunds(build_session_factory(engine), settings, gateway)
    finally:
        await gateway.aclose()
        await engine.dispose()


async def test_refunds_go_through_razorpay_and_its_refund_webhook(rzp: Rzp) -> None:
    p = await placed_via_webhook(rzp)
    s = p.shop
    assert (await modify(rzp.app, p, [(s.biryani_small, 1)])).status_code == 200  # 5000 owed
    run = await refunds_job(rzp)
    assert run.succeeded == 1 and rzp.fake.refund_calls() == 1
    refund = next(iter(rzp.fake.refunds.values()))
    assert refund["amount"] == 5000 and refund["notes"]["idempotency_key"].startswith("refund:")
    p.detail = await detail(rzp.app, p.buyer, p.order_id)
    assert p.detail["payment_status"] == "PARTIALLY_REFUNDED"

    rzp.fake.refund_status = "pending"  # Razorpay accepts, the money moves later
    assert (await cancel(rzp.app, p)).status_code == 200
    run = await refunds_job(rzp)
    assert (run.pending, run.succeeded) == (1, 0)
    pending_id = next(r["id"] for r in rzp.fake.refunds.values() if r["status"] == "pending")
    rzp.fake.refunds[pending_id]["status"] = "processed"
    hook = await rzp.webhook("refund.processed", "refund", rzp.fake.refunds[pending_id])
    assert (hook.status_code, hook.json()["data"]["outcome"]) == (200, "accepted")
    o = await detail(rzp.app, p.buyer, p.order_id)
    assert (o["status"], o["payment_status"]) == ("REFUNDED", "REFUNDED")
    assert [r["status"] for r in await db_rows(rzp.app.db, "SELECT status FROM refunds ORDER BY created_at")] == [
        "SUCCEEDED",
        "SUCCEEDED",
    ]
    assert rzp.fake.refund_calls() == 2


async def test_admin_verify_recovers_a_lost_webhook(rzp: Rzp) -> None:
    s, _, pending = await start(rzp)
    rzp.fake.pay(order_ref(pending))  # paid, but the webhook never arrives
    intent_id = await db_val(rzp.app.db, "SELECT id FROM payment_intents")
    headers = {**s.root, "Origin": ADMIN_ORIGIN}
    resp = await rzp.app.client.post(f"{ADMIN}/payments/{intent_id}/verify", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["action"] == "capture_recorded" and resp.json()["data"]["provider"] == "CAPTURED"
    assert await consume(rzp) == [Outcome.PROCESSED]
    assert await db_val(rzp.app.db, "SELECT count(*) FROM orders") == 1
    assert await db_val(rzp.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'payment.verify'") == 1
    again = await rzp.app.client.post(f"{ADMIN}/payments/{intent_id}/verify", headers=headers)
    assert again.json()["data"]["action"] == "none"
    listed = await rzp.app.client.get(f"{ADMIN}/payments/refunds", headers=headers)
    assert listed.status_code == 200 and listed.json()["data"] == []
