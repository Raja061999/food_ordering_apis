"""
Refunds (6a, ADR 0027) on Postgres with the mock provider: a paid order's refund due (5c) becomes refunds, partial
then full (a cancelled, fully refunded order -> REFUNDED through the state machine); exactly once at the provider
across a crash after its answer and with 5 concurrent issuers; an outage retried; a refund the provider fails gives
the amount back to refund due and stops after REFUND_MAX_FAILURES; a late capture refunded; refunds racing modifies.
The order verifier (now with REFUNDS_ISSUED) passes after every case.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.core.db import build_session_factory
from app.messaging.base_consumer import Outcome
from app.modules.orders.maintenance import verify_orders
from app.modules.payments import refunds as refunds_module
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.gateway import GuardedGateway
from app.modules.payments.refunds import REFUND_MAX_FAILURES, RefundRun, issue, plan, run_refunds
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import buyer, checkout, ready_shop
from tests.integration.coupon_support import sql
from tests.integration.order_change_support import Placed, as_uuid, cancel, detail, modify, place
from tests.integration.payment_support import deliver, gateway_control, pay, payments_consumer, ref_of

pytestmark = pytest.mark.db


@dataclass
class Env:
    app: DbApp
    factory: Any
    settings: Settings
    gateway: GuardedGateway

    async def run(self) -> RefundRun:
        return await run_refunds(self.factory, self.settings, self.gateway)


@pytest.fixture
async def env(make_db_app: DbAppFactory) -> AsyncIterator[Env]:
    app = await make_db_app(RATE_LIMIT_AUTH=1000)
    engine = create_async_engine(app.db.app_url, pool_size=20, max_overflow=0)
    settings = make_settings(DATABASE_URL=app.db.app_url)
    gateway = build_gateway(settings)
    try:
        yield Env(app, build_session_factory(engine), settings, gateway)
    finally:
        await gateway.aclose()
        await engine.dispose()


async def paid_order(env: Env, phone: str = "+919876543201", **kw: Any) -> Placed:
    shop = kw.pop("shop", None) or await ready_shop(env.app)
    return await place(env.app, phone, (shop.biryani_small, 1), (shop.cola, 1), shop=shop, method="ONLINE", **kw)


async def problems(env: Env, *orders: Placed) -> list[tuple[str, str]]:
    async with env.factory() as session:
        return [(str(p.order_id), p.check) for p in await verify_orders(session, [as_uuid(o.order_id) for o in orders])]


async def refunds_fail(env: Env, fail: bool) -> None:
    """The mock provider fails every new refund (its control row may have been truncated: upsert it)."""
    await sql(
        env.app.db,
        "INSERT INTO mock_gateway_control (id, down, latency_ms, refunds_fail) VALUES (1, false, 0, $1)"
        " ON CONFLICT (id) DO UPDATE SET refunds_fail = EXCLUDED.refunds_fail",
        fail,
    )


async def refunds_of(env: Env) -> list[tuple[str, int, str]]:
    rows = await db_rows(env.app.db, "SELECT kind, amount_paise, status FROM refunds ORDER BY created_at")
    return [(r["kind"], r["amount_paise"], r["status"]) for r in rows]


async def test_partial_then_full_refund_ends_refunded(env: Env) -> None:
    p = await paid_order(env)
    s = p.shop
    down = await modify(env.app, p, [(s.biryani_small, 1)])  # 29900 -> 24900: 5000 owed
    assert down.status_code == 200, down.text
    run = await env.run()
    assert (run.planned, run.succeeded) == (1, 1)
    assert await refunds_of(env) == [("ORDER", 5000, "SUCCEEDED")]
    o = await detail(env.app, p.buyer, p.order_id)
    assert (o["refund_due_paise"], o["payment_status"], o["status"]) == (0, "PARTIALLY_REFUNDED", "PENDING")
    intent = (await db_rows(env.app.db, "SELECT status, refunded_paise FROM payment_intents"))[0]
    assert (intent["status"], intent["refunded_paise"]) == ("PARTIALLY_REFUNDED", 5000)
    assert await db_val(env.app.db, "SELECT count(*) FROM mock_gateway_refunds") == 1
    assert await problems(env, p) == []

    p.detail = o
    gone = await cancel(env.app, p)  # the rest (24900) is owed
    assert gone.status_code == 200 and gone.json()["data"]["refund_due_paise"] == 24900, gone.text
    run = await env.run()
    assert (run.planned, run.succeeded) == (1, 1)
    o = await detail(env.app, p.buyer, p.order_id)
    assert (o["status"], o["payment_status"], o["refund_due_paise"]) == ("REFUNDED", "REFUNDED", 0)
    assert [(t["from_status"], t["to_status"]) for t in o["timeline"]][-1] == ("CANCELLED", "REFUNDED")
    assert await db_val(env.app.db, "SELECT status FROM payment_intents") == "REFUNDED"
    assert (await env.run()).planned == 0  # nothing owed any more
    events = [
        r["event_type"]
        for r in await db_rows(
            env.app.db, "SELECT event_type FROM outbox_events WHERE event_type LIKE 'Refund%' ORDER BY seq"
        )
    ]
    assert events == ["RefundRequested", "RefundSucceeded"] * 2
    assert await problems(env, p) == []


async def test_a_crash_after_the_providers_answer_never_refunds_twice(env: Env) -> None:
    p = await paid_order(env)
    assert (await modify(env.app, p, [(p.shop.biryani_small, 1)])).status_code == 200

    async def crash(point: str) -> None:
        raise RuntimeError(f"killed at {point}")

    run = RefundRun()
    await plan(env.factory, env.settings, run)
    with pytest.raises(RuntimeError, match="after_provider"):
        await issue(env.factory, env.settings, env.gateway, run, faults=crash)
    assert await refunds_of(env) == [("ORDER", 5000, "PROCESSING")]  # the provider HAS the refund; we did not settle
    await sql(env.app.db, "UPDATE refunds SET claimed_at = now() - interval '1 hour'")  # the claim times out
    again = await env.run()
    assert again.succeeded == 1
    assert await refunds_of(env) == [("ORDER", 5000, "SUCCEEDED")]
    assert await db_val(env.app.db, "SELECT count(*) FROM mock_gateway_refunds") == 1  # the SAME refund, found by key
    assert await problems(env, p) == []


async def test_concurrent_issuers_refund_each_row_once(env: Env) -> None:
    shop = await ready_shop(env.app)
    orders = [await paid_order(env, f"+9198765{40000 + i:05d}", shop=shop) for i in range(3)]
    for p in orders:
        assert (await modify(env.app, p, [(shop.biryani_small, 1)])).status_code == 200
    await plan(env.factory, env.settings, RefundRun())
    runs = [RefundRun() for _ in range(5)]
    await asyncio.gather(*(issue(env.factory, env.settings, env.gateway, r) for r in runs))
    assert sum(r.succeeded for r in runs) == 3  # every row by exactly one issuer (SKIP LOCKED claim)
    assert await db_val(env.app.db, "SELECT count(*) FROM mock_gateway_refunds") == 3
    assert await problems(env, *orders) == []


async def test_provider_down_is_retried_later(env: Env) -> None:
    p = await paid_order(env)
    assert (await modify(env.app, p, [(p.shop.biryani_small, 1)])).status_code == 200
    await gateway_control(env.app, down=True)
    run = await env.run()
    assert (run.planned, run.retry_later, run.succeeded) == (1, 1, 0)
    assert await refunds_of(env) == [("ORDER", 5000, "REQUESTED")]  # unclaimed: the next run tries again
    await gateway_control(env.app, down=False)
    env.gateway.breaker.record_success()  # the breaker would re-close on its own after PAYMENT_BREAKER_RESET_S
    assert (await env.run()).succeeded == 1
    assert await problems(env, p) == []


async def test_a_failed_refund_is_owed_again_and_retried_up_to_the_cap(env: Env) -> None:
    p = await paid_order(env)
    assert (await modify(env.app, p, [(p.shop.biryani_small, 1)])).status_code == 200
    await refunds_fail(env, True)
    first = await env.run()
    assert first.failed == 1
    o = await detail(env.app, p.buyer, p.order_id)
    assert (o["refund_due_paise"], o["payment_status"]) == (5000, "CAPTURED")  # owed again (derived)
    assert await problems(env, p) == []
    for _ in range(REFUND_MAX_FAILURES):
        await env.run()
    statuses = [r[2] for r in await refunds_of(env)]
    assert statuses == ["FAILED"] * REFUND_MAX_FAILURES  # a new row (new order version) per try, then blocked
    blocked = await env.run()
    assert blocked.blocked == [p.order_id] and blocked.planned == 0
    await refunds_fail(env, False)
    assert await problems(env, p) == []


async def test_a_late_capture_is_refunded_in_full(env: Env) -> None:
    shop = await ready_shop(env.app)
    b = await buyer(env.app, shop, "+919876543209", (shop.biryani_small, 1))
    pending = (await checkout(env.app, b, "key-late-0001", method="ONLINE")).json()
    await pay(env.app, ref_of(pending), "fail")  # declined: the checkout compensates ...
    await pay(env.app, ref_of(pending), "succeed")  # ... and then the customer pays on the page anyway
    async with payments_consumer(env.app) as consumer:
        assert await deliver(consumer) == [Outcome.PROCESSED, Outcome.PROCESSED]
    assert await db_val(env.app.db, "SELECT needs_refund FROM payment_intents") is True
    run = await env.run()
    assert (run.planned, run.succeeded) == (1, 1)
    assert await refunds_of(env) == [("LATE_CAPTURE", 24900, "SUCCEEDED")]
    intent = (await db_rows(env.app.db, "SELECT status, needs_refund, refunded_paise FROM payment_intents"))[0]
    assert (intent["status"], intent["needs_refund"], intent["refunded_paise"]) == ("REFUNDED", False, 24900)
    assert (await env.run()).planned == 0


async def test_refunds_racing_modifies_keep_every_invariant(env: Env) -> None:
    p = await paid_order(env)
    s = p.shop
    bodies = [[(s.biryani_small, 1)], [(s.cola, 1)], [(s.biryani_small, 1), (s.cola, 1)], [(s.cola, 1)]]
    for lines in bodies:
        p.detail = await detail(env.app, p.buyer, p.order_id)
        resp, _ = await asyncio.gather(modify(env.app, p, lines), env.run())
        assert resp.status_code in (200, 409), resp.text  # 409 STALE_VERSION when the refund bumped the version
    await env.run()
    o = await detail(env.app, p.buyer, p.order_id)
    issued = await db_val(env.app.db, "SELECT coalesce(sum(amount_paise), 0) FROM refunds WHERE status <> 'FAILED'")
    assert o["captured_paise"] - issued >= o["payable_paise"]  # never refunded more than the order no longer costs
    assert await problems(env, p) == []
    assert refunds_module.REFUND_MAX_FAILURES == REFUND_MAX_FAILURES


async def test_a_refund_goes_back_through_the_provider_that_took_the_money(env: Env) -> None:
    """Paid through the mock, the job configured for another provider: the refund waits; it is never sent there."""
    p = await paid_order(env)
    assert (await modify(env.app, p, [(p.shop.biryani_small, 1)])).status_code == 200

    class OtherProvider:
        name = "razorpay"

        async def refund(self, *a: object) -> object:  # pragma: no cover - must never be called
            raise AssertionError("refund sent to the wrong provider")

    run = await run_refunds(env.factory, env.settings, OtherProvider())  # type: ignore[arg-type]
    assert (run.planned, run.wrong_provider, run.succeeded) == (1, 1, 0)
    assert await refunds_of(env) == [("ORDER", 5000, "REQUESTED")]  # waiting, not failed
    assert (await env.run()).succeeded == 1  # the right provider (the mock) refunds it
    assert await problems(env, p) == []
