"""
ONLINE checkout (5b-2) on Postgres: 202 + pay_url, the mock provider's capture / decline, the payments consumer
(exactly once, out of order: capture wins, late capture -> needs_refund), payment timeout reconciled with the provider
(nothing paid -> void + compensate; paid but notification late -> the capture wins), the provider down (503 stored,
breaker opens), and one live checkout per customer.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.messaging.base_consumer import Outcome
from app.modules.checkout.recovery import resume_stuck
from app.modules.payments.gateway import GatewayStatus, MockGateway, PaymentGatewayUnavailableError
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import CART, db_rows, db_val
from tests.integration.checkout_support import CHECKOUT, buyer, checkout, ready_shop, shown_hash
from tests.integration.coupon_support import insert_coupon, sql
from tests.integration.payment_support import deliver, gateway_control, pay, payments_consumer, pending_events, ref_of

pytestmark = pytest.mark.db
A, B = "+919876543201", "+919876543202"


async def online_buyer(app: DbApp, phone: str = A, *, coupon: str | None = "TENOFF") -> Any:
    s = await ready_shop(app)
    if coupon:
        await insert_coupon(app.db, coupon)
    b = await buyer(app, s, phone, (s.biryani_small, 1))
    if coupon:
        assert (await app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": coupon})).json()["data"][
            "applied"
        ]
    return s, b


async def state(app: DbApp) -> dict[str, Any]:
    saga = (await db_rows(app.db, "SELECT state, failure FROM checkout_sagas"))[0]
    intent = (await db_rows(app.db, "SELECT status, needs_refund FROM payment_intents"))[0]
    redemption = await db_val(app.db, "SELECT state FROM coupon_redemptions LIMIT 1")
    return {
        "saga": (saga["state"], saga["failure"]),
        "intent": (intent["status"], intent["needs_refund"]),
        "orders": await db_val(app.db, "SELECT count(*) FROM orders"),
        "coupon": redemption,
        "mock": await db_val(app.db, "SELECT status FROM mock_gateway_payments"),
    }


async def test_online_checkout_pays_then_places_the_order(db_app: DbApp) -> None:
    _, b = await online_buyer(db_app)
    shown = await shown_hash(db_app, b)
    first = await checkout(db_app, b, "key-online-0001", pricing_hash=shown, method="ONLINE")
    assert first.status_code == 202, first.text
    pending = first.json()
    assert pending["data"]["state"] == "PAYMENT_PENDING" and pending["data"]["payment"]["status"] == "PENDING"
    assert pending["data"]["payment"]["amount_paise"] == 19900 - 1990 + 1000 + 4000  # 10 % coupon, fees
    again = await checkout(db_app, b, "key-online-0001", pricing_hash=shown, method="ONLINE")
    assert (again.status_code, again.json()["data"]) == (202, pending["data"])  # same key while pending: same 202
    saga_id = pending["data"]["saga_id"]
    status = (await db_app.client.get(f"{CHECKOUT}/{saga_id}", headers=b.headers)).json()["data"]
    assert (
        status["state"] == "PAYMENT_PENDING"
        and status["payment"]["intent_id"] == pending["data"]["payment"]["intent_id"]
    )
    assert await db_val(db_app.db, "SELECT count(*) FROM orders") == 0  # nothing placed before the money

    await pay(db_app, ref_of(pending))
    async with payments_consumer(db_app) as consumer:
        assert await deliver(consumer) == [Outcome.PROCESSED]
    assert await state(db_app) == {
        "saga": ("COMPLETED", None),
        "intent": ("CAPTURED", False),
        "orders": 1,
        "coupon": "REDEEMED",
        "mock": "CAPTURED",
    }
    order = (await db_rows(db_app.db, "SELECT payment_method, payment_status, payable_paise FROM orders"))[0]
    assert (order["payment_method"], order["payment_status"], order["payable_paise"]) == ("ONLINE", "CAPTURED", 22910)
    final = await checkout(db_app, b, "key-online-0001", pricing_hash=shown, method="ONLINE")
    assert final.status_code == 201 and final.json()["data"]["state"] == "COMPLETED"  # the stored final answer
    assert await db_val(db_app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderPlaced'") == 1


async def test_declined_payment_compensates_and_the_intent_can_no_longer_be_paid(db_app: DbApp) -> None:
    _, b = await online_buyer(db_app)
    pending = (await checkout(db_app, b, "key-decline-001", method="ONLINE")).json()
    await pay(db_app, ref_of(pending), "fail")
    async with payments_consumer(db_app) as consumer:
        await deliver(consumer)
    assert await state(db_app) == {
        "saga": ("FAILED", "PAYMENT_FAILED"),
        "intent": ("VOIDED", False),  # voided at the provider during compensation
        "orders": 0,
        "coupon": "RELEASED",
        "mock": "VOIDED",
    }
    answer = await checkout(db_app, b, "key-decline-001", method="ONLINE")
    assert answer.status_code == 402 and answer.json()["errors"][0]["code"] == "PAYMENT_FAILED"
    late = await pay(db_app, ref_of(pending), "succeed", expect=409)  # the hosted page refuses a voided payment
    assert "VOIDED" in late["detail"]


@pytest.mark.parametrize("order", ["capture_first", "failure_first"])
async def test_reordered_and_duplicated_payment_events(db_app: DbApp, order: str) -> None:
    """The card is declined, then the customer retries on the provider's page and pays: two notifications, which
    arrive in either order and twice each. Capture wins; a capture after we gave up is kept and flagged for refund."""
    _, b = await online_buyer(db_app)
    pending = (await checkout(db_app, b, "key-reorder-001", method="ONLINE")).json()
    await pay(db_app, ref_of(pending), "fail")
    await pay(db_app, ref_of(pending), "succeed")
    async with payments_consumer(db_app) as consumer:
        failed, captured = await pending_events(consumer)
        rows = [captured, failed] if order == "capture_first" else [failed, captured]
        with capture_logs() as logs:
            outcomes = await deliver(consumer, [*rows, *rows])  # each event twice
    assert outcomes == [Outcome.PROCESSED, Outcome.PROCESSED, Outcome.DUPLICATE, Outcome.DUPLICATE]
    now = await state(db_app)
    if order == "capture_first":
        assert now == {
            "saga": ("COMPLETED", None),
            "intent": ("CAPTURED", False),
            "orders": 1,
            "coupon": "REDEEMED",
            "mock": "CAPTURED",
        }
    else:  # the failure compensated first; the provider says CAPTURED at void time: keep the money, refund it
        assert now == {
            "saga": ("FAILED", "PAYMENT_FAILED"),
            "intent": ("CAPTURED", True),
            "orders": 0,
            "coupon": "RELEASED",
            "mock": "CAPTURED",
        }
        assert await db_val(db_app.db, "SELECT count(*) FROM payment_intents WHERE needs_refund") == 1
    assert not [e for e in logs if e.get("log_level") == "error"]


@pytest.mark.parametrize("paid", [False, True], ids=["never_paid", "paid_notification_late"])
async def test_payment_timeout_is_reconciled_with_the_provider(db_app: DbApp, paid: bool) -> None:
    _, b = await online_buyer(db_app)
    pending = (await checkout(db_app, b, "key-timeout-001", method="ONLINE")).json()
    if paid:
        await pay(db_app, ref_of(pending))  # paid, but its notification has not been delivered yet
    await sql(db_app.db, "UPDATE payment_intents SET expires_at = now() - interval '1 second'")
    await sql(db_app.db, "UPDATE checkout_sagas SET deadline_at = now() - interval '1 second'")
    settings = make_settings(DATABASE_URL=db_app.db.app_url)
    async with payments_consumer(db_app) as consumer:
        report = await resume_stuck(consumer.session_factory, settings)
        assert report.reconciled == {"captured" if paid else "timed_out": 1}
        if paid:  # the late notification arrives AFTER the reconciliation placed the order: nothing happens twice
            assert await deliver(consumer) == [Outcome.PROCESSED]
    now = await state(db_app)
    if paid:
        assert (now["saga"], now["intent"], now["orders"], now["coupon"]) == (
            ("COMPLETED", None),
            ("CAPTURED", False),
            1,
            "REDEEMED",
        )
    else:
        assert now == {
            "saga": ("FAILED", "PAYMENT_TIMEOUT"),
            "intent": ("VOIDED", False),
            "orders": 0,
            "coupon": "RELEASED",
            "mock": "VOIDED",
        }
        answer = await checkout(db_app, b, "key-timeout-001", method="ONLINE")
        assert answer.status_code == 409 and answer.json()["errors"][0]["code"] == "PAYMENT_TIMED_OUT"


async def test_provider_down_compensates_and_the_breaker_opens(db_app: DbApp) -> None:
    """SPEC acceptance: kill the payment mock -> the circuit breaker opens and the saga compensates."""
    s = await ready_shop(db_app)
    await gateway_control(db_app, down=True, latency_ms=300)
    timings: list[float] = []
    b = await buyer(db_app, s, A, (s.cola, 1))  # a failed saga is terminal: the same cart can try again (new key)
    with capture_logs() as logs:
        for i in range(5):
            started = time.monotonic()
            resp = await checkout(db_app, b, f"key-down-{i:05d}", method="ONLINE")
            timings.append(time.monotonic() - started)
            assert resp.status_code == 503 and resp.json()["errors"][0]["code"] == "PAYMENT_GATEWAY_UNAVAILABLE", (
                resp.text
            )
            again = await checkout(db_app, b, f"key-down-{i:05d}", method="ONLINE")
            assert again.json() == resp.json()  # the failure is the key's stored answer
    assert [e["breaker"] for e in logs if e["event"] == "breaker.opened"] == ["payment-mock"]
    # the first 3 calls waited for the (slow, dead) provider; once open, the breaker fails fast
    assert min(timings[:3]) >= 0.3 and max(timings[3:]) < 0.3, timings
    assert (
        await db_val(db_app.db, "SELECT count(*) FROM checkout_sagas WHERE failure = 'PAYMENT_GATEWAY_UNAVAILABLE'")
        == 5
    )
    assert await db_val(db_app.db, "SELECT count(*) FROM payment_intents") == 0  # nothing to charge or void


async def test_one_live_checkout_per_customer(db_app: DbApp) -> None:
    s, b = await online_buyer(db_app, coupon=None)
    pending = await checkout(db_app, b, "key-live-000001", method="ONLINE")
    assert pending.status_code == 202
    cod = await checkout(db_app, b, "key-live-000002", pricing_hash=await shown_hash(db_app, b))
    assert cod.status_code == 409 and cod.json()["errors"][0]["code"] == "CHECKOUT_IN_PROGRESS", cod.text
    other = await buyer(db_app, s, B, (s.cola, 1))  # another customer is not affected
    assert (await checkout(db_app, other, "key-live-000003")).status_code == 201
    assert uuid.UUID(pending.json()["data"]["saga_id"])


async def test_a_paid_order_is_placed_even_if_the_cart_was_edited_meanwhile(db_app: DbApp) -> None:
    """The customer paid for the SNAPSHOT: an edit during the payment never cancels a paid order; the edited cart is
    left alone (not checked out) so the new items are not lost."""
    s, b = await online_buyer(db_app, coupon=None)
    pending = (await checkout(db_app, b, "key-edited-0001", method="ONLINE")).json()
    added = await db_app.client.post(
        f"{CART}/items", headers=b.headers, json={"outlet_id": s.outlet, "variant_id": s.cola, "qty": 1}
    )
    assert added.status_code == 200, added.text
    await pay(db_app, ref_of(pending))
    async with payments_consumer(db_app) as consumer:
        await deliver(consumer)
    order = (await db_rows(db_app.db, "SELECT cart_id, payable_paise FROM orders"))[0]
    assert order["cart_id"] is None and order["payable_paise"] == pending["data"]["payment"]["amount_paise"]
    assert await db_val(db_app.db, "SELECT count(*) FROM order_items") == 1  # the snapshot: biryani only
    assert await db_val(db_app.db, "SELECT status FROM carts") == "ACTIVE"  # the edited cart is kept
    assert await db_val(db_app.db, "SELECT state FROM checkout_sagas") == "COMPLETED"


async def test_mock_provider_routes_exist_only_with_the_mock_gateway(make_db_app: Any) -> None:
    mock = await make_db_app()
    assert (await mock.client.put("/debug/mock-gateway/control", json={})).status_code == 200
    disabled = await make_db_app(PAYMENT_GATEWAY="disabled")
    assert (await disabled.client.put("/debug/mock-gateway/control", json={})).status_code == 404


class StrictVoidGateway:
    """Like real providers: voiding a CAPTURED payment is an ERROR, not a status. Reconciliation must ask first."""

    name = "mock"

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def create_intent(self, key: str, amount_paise: int) -> Any:
        return await self.inner.create_intent(key, amount_paise)

    async def status(self, ref: str) -> Any:
        return await self.inner.status(ref)

    async def void(self, ref: str) -> Any:
        if (await self.inner.status(ref)).status == GatewayStatus.CAPTURED:
            raise PaymentGatewayUnavailableError("cannot void a captured payment")
        return await self.inner.void(ref)

    async def refund(self, key: str, ref: str, amount_paise: int) -> Any:
        return await self.inner.refund(key, ref, amount_paise)

    async def refund_status(self, ref: str, refund_ref: str) -> Any:
        return await self.inner.refund_status(ref, refund_ref)


async def test_reconciliation_asks_the_provider_before_voiding(db_app: DbApp) -> None:
    _, b = await online_buyer(db_app)
    pending = (await checkout(db_app, b, "key-strict-0001", method="ONLINE")).json()
    await pay(db_app, ref_of(pending))  # paid; notification not delivered
    await sql(db_app.db, "UPDATE payment_intents SET expires_at = now() - interval '1 second'")
    await sql(db_app.db, "UPDATE checkout_sagas SET deadline_at = now() - interval '1 second'")
    settings = make_settings(DATABASE_URL=db_app.db.app_url)
    async with payments_consumer(db_app) as consumer:
        strict = StrictVoidGateway(MockGateway(consumer.session_factory, settings.MOCK_GATEWAY_PAY_URL))
        report = await resume_stuck(consumer.session_factory, settings, gateway=strict)
    assert report.reconciled == {"captured": 1} and report.errors == 0
    assert (await state(db_app))["saga"] == ("COMPLETED", None)
