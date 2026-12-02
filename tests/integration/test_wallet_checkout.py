"""
Paying with the wallet (6b, ADR 0028) on Postgres, payments on the mock simulation:
  WALLET (all of it) -> a WALLET / CAPTURED order and one ORDER_PAYMENT entry; not enough -> 409, nothing written;
  use_wallet + COD / ONLINE -> the wallet pays first, COD collects or the gateway captures the rest (the COD cap on the
  cash part); a declined payment compensates and reverses the wallet debit; the wallet spent between pricing and the
  debit -> INSUFFICIENT_WALLET_BALANCE (compensated); a crash after the debit's commit never debits twice;
  refunds: wallet-paid -> back to the wallet; split -> the gateway part first, the rest to the wallet; refund_to_wallet
  -> all to the wallet; a modify below the wallet part refunds the difference to the wallet. Ledger + order verifiers
  pass after every case.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.common.static_data.checkout import SagaState
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.wallet import EntryKind
from app.core.db import build_session_factory
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import Outcome
from app.modules.checkout.facade import CheckoutFacade
from app.modules.flags.service import FlagService
from app.modules.orders.maintenance import verify_orders
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.refunds import run_refunds
from app.modules.wallet.ledger import Ledger
from app.modules.wallet.reconciliation import verify_ledger
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.checkout_support import Buyer, buyer, checkout, ready_shop, shown_hash
from tests.integration.coupon_support import CUSTOMER, Shop
from tests.integration.order_change_support import Placed, as_uuid, cancel, detail, modify
from tests.integration.payment_support import deliver, pay, payments_consumer, ref_of

pytestmark = pytest.mark.db
WALLET = f"{CUSTOMER}/wallet"


@dataclass
class Env:
    app: DbApp
    shop: Shop
    factory: Any
    settings: Any

    async def fund(self, customer_id: uuid.UUID, amount: int) -> None:
        async with UnitOfWork(self.factory) as uow:
            await Ledger(uow.session, self.settings).post(
                EntryKind.ADJUSTMENT,
                customer_id,
                amount,
                key=f"fund:{uuid.uuid4()}",
                reference_type="test",
                reference_id=uuid.uuid4(),
                actor_type="SYSTEM",
            )
            await uow.commit()

    async def balance(self, b: Buyer) -> int:
        return int((await self.app.client.get(WALLET, headers=b.headers)).json()["data"]["balance_paise"])

    async def refunds(self) -> Any:
        gateway = build_gateway(self.settings)
        try:
            return await run_refunds(self.factory, self.settings, gateway)
        finally:
            await gateway.aclose()

    async def clean(self, *order_ids: str) -> None:
        async with self.factory() as session:
            assert await verify_ledger(session) == []
            assert await verify_orders(session, [as_uuid(o) for o in order_ids]) == []


@pytest.fixture
async def env(make_db_app: DbAppFactory) -> AsyncIterator[Env]:
    app = await make_db_app(RATE_LIMIT_AUTH=1000)
    engine = create_async_engine(app.db.app_url, pool_size=20, max_overflow=0)
    try:
        yield Env(app, await ready_shop(app), build_session_factory(engine), make_settings(DATABASE_URL=app.db.app_url))
    finally:
        await engine.dispose()


async def shopper(env: Env, phone: str = "+919876543201", wallet: int = 0) -> Buyer:
    b = await buyer(env.app, env.shop, phone, (env.shop.biryani_small, 1), (env.shop.cola, 1))  # 29900 with fees
    if wallet:
        await env.fund(b.customer_id, wallet)
    return b


async def order_of(env: Env, b: Buyer, resp: Any) -> Placed:
    order_id = resp.json()["data"]["order"]["id"]
    return Placed(env.shop, b, order_id, await detail(env.app, b, order_id))


async def test_wallet_pays_everything(env: Env) -> None:
    b = await shopper(env, wallet=50_000)
    resp = await checkout(env.app, b, "key-wallet-0001", method="WALLET")
    assert resp.status_code == 201, resp.text
    assert resp.json()["data"]["order"]["wallet_applied_paise"] == 29_900
    p = await order_of(env, b, resp)
    assert (p.detail["payment_method"], p.detail["payment_status"]) == ("WALLET", "CAPTURED")
    assert (p.detail["payable_paise"], p.detail["captured_paise"]) == (0, 29_900)
    assert await env.balance(b) == 50_000 - 29_900
    kinds = [r["kind"] for r in await db_rows(env.app.db, "SELECT kind FROM ledger_entries ORDER BY created_at")]
    assert kinds == ["ADJUSTMENT", "ORDER_PAYMENT"]
    gone = await cancel(env.app, p)  # cancel -> everything back to the wallet
    assert gone.status_code == 200 and gone.json()["data"]["refund_due_paise"] == 29_900
    run = await env.refunds()
    assert run.succeeded == 1 and await env.balance(b) == 50_000
    o = await detail(env.app, b, p.order_id)
    assert (o["status"], o["payment_status"]) == ("REFUNDED", "REFUNDED")
    assert await db_val(env.app.db, "SELECT destination FROM refunds") == "WALLET"
    await env.clean(p.order_id)


async def test_not_enough_in_the_wallet_writes_nothing(env: Env) -> None:
    b = await shopper(env, wallet=10_000)
    resp = await checkout(env.app, b, "key-wallet-0002", method="WALLET")
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "INSUFFICIENT_WALLET_BALANCE"
    assert await db_val(env.app.db, "SELECT count(*) FROM checkout_sagas") == 0
    assert await env.balance(b) == 10_000


async def test_wallet_first_then_cash_on_delivery(env: Env) -> None:
    b = await shopper(env, wallet=10_000)
    resp = await checkout(env.app, b, "key-wallet-0003", method="COD", use_wallet=True)
    assert resp.status_code == 201, resp.text
    p = await order_of(env, b, resp)
    assert (p.detail["payment_method"], p.detail["wallet_applied_paise"], p.detail["payable_paise"]) == (
        "COD",
        10_000,
        19_900,
    )
    assert await env.balance(b) == 0
    # a modify below the wallet part: the cash due drops to 0 and the difference goes back to the wallet
    s = env.shop
    down = await modify(env.app, p, [(s.cola, 1)])  # 5000 + 1000 + 4000 = 10000 -> exactly the wallet part
    assert down.status_code == 200, down.text
    assert (down.json()["data"]["order"]["payable_paise"], down.json()["data"]["order"]["refund_due_paise"]) == (0, 0)
    p.detail = down.json()["data"]["order"]
    gone = await cancel(env.app, p)
    assert gone.json()["data"]["refund_due_paise"] == 10_000  # only the wallet part was paid (COD: nothing collected)
    await env.refunds()
    assert await env.balance(b) == 10_000
    await env.clean(p.order_id)


async def test_cod_cap_applies_to_the_cash_part(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_AUTH=1000, COD_MAX_ORDER_PAISE=20_000)
    engine = create_async_engine(app.db.app_url)
    try:
        e = Env(app, await ready_shop(app), build_session_factory(engine), make_settings(DATABASE_URL=app.db.app_url))
        b = await shopper(e)
        refused = await checkout(app, b, "key-wallet-0004", method="COD")
        assert refused.status_code == 422 and refused.json()["errors"][0]["code"] == "COD_LIMIT_EXCEEDED"
        await e.fund(b.customer_id, 10_000)  # 29900 - 10000 = 19900 in cash: under the cap
        ok = await checkout(app, b, "key-wallet-0005", method="COD", use_wallet=True)
        assert ok.status_code == 201, ok.text
    finally:
        await engine.dispose()


@pytest.mark.parametrize("to_wallet", [False, True], ids=["original_method", "refund_to_wallet"])
async def test_wallet_plus_online_refunds_by_destination(env: Env, to_wallet: bool) -> None:
    b = await shopper(env, wallet=9_900)
    pending = await checkout(env.app, b, "key-wallet-0006", method="ONLINE", use_wallet=True)
    assert pending.status_code == 202, pending.text
    assert pending.json()["data"]["payment"]["amount_paise"] == 20_000  # the gateway is asked for the rest only
    await pay(env.app, ref_of(pending.json()))
    async with payments_consumer(env.app) as consumer:
        assert await deliver(consumer) == [Outcome.PROCESSED]
    order_id = str(await db_val(env.app.db, "SELECT id FROM orders"))
    o = await detail(env.app, b, order_id)
    assert (o["payment_method"], o["wallet_applied_paise"], o["captured_paise"]) == ("ONLINE", 9_900, 29_900)
    p = Placed(env.shop, b, order_id, o)
    resp = await env.app.client.post(
        f"{CUSTOMER}/orders/{order_id}/cancel",
        headers={**b.headers, "Idempotency-Key": "key-wallet-cancel-1"},
        json={"reason": "CUSTOMER_CHANGED_MIND", "refund_to_wallet": to_wallet},
    )
    assert resp.status_code == 200 and resp.json()["data"]["refund_due_paise"] == 29_900, resp.text
    run = await env.refunds()
    rows = await db_rows(env.app.db, "SELECT destination, amount_paise, status FROM refunds ORDER BY destination")
    if to_wallet:
        assert [(r["destination"], r["amount_paise"]) for r in rows] == [("WALLET", 29_900)]
        assert await env.balance(b) == 29_900
    else:  # the provider gives back what it took first, the wallet gets its own part back
        assert [(r["destination"], r["amount_paise"]) for r in rows] == [("GATEWAY", 20_000), ("WALLET", 9_900)]
        assert await env.balance(b) == 9_900
    assert run.succeeded == len(rows) and all(r["status"] == "SUCCEEDED" for r in rows)
    assert (await detail(env.app, b, order_id))["status"] == "REFUNDED"
    await env.clean(p.order_id)


async def test_a_declined_payment_reverses_the_wallet_debit(env: Env) -> None:
    b = await shopper(env, wallet=9_900)
    pending = await checkout(env.app, b, "key-wallet-0007", method="ONLINE", use_wallet=True)
    assert await env.balance(b) == 0  # debited while the payment is pending
    await pay(env.app, ref_of(pending.json()), "fail")
    async with payments_consumer(env.app) as consumer:
        assert await deliver(consumer) == [Outcome.PROCESSED]
    assert await db_val(env.app.db, "SELECT state FROM checkout_sagas") == "FAILED"
    assert await env.balance(b) == 9_900  # the reversal gave it back
    kinds = [r["kind"] for r in await db_rows(env.app.db, "SELECT kind FROM ledger_entries ORDER BY created_at")]
    assert kinds == ["ADJUSTMENT", "ORDER_PAYMENT", "ORDER_PAYMENT_REVERSAL"]
    await env.clean()


class Spend:
    """A fault hook: spend the wallet elsewhere right before the step that leaves `state` commits."""

    def __init__(self, env: Env, b: Buyer, state: SagaState, *, crash_after: bool = False) -> None:
        self.env, self.b, self.state, self.crash_after, self.fired = env, b, state, crash_after, False

    async def before_commit(self, state: SagaState) -> None:
        if state is self.state and not self.crash_after and not self.fired:
            self.fired = True
            await self.env.fund(self.b.customer_id, -await self.env.balance(self.b))  # drained by another order

    async def after_commit(self, state: SagaState) -> None:
        if state is self.state and self.crash_after and not self.fired:
            self.fired = True
            raise RuntimeError("process killed right after the wallet step committed")


def facade(env: Env, faults: Any) -> CheckoutFacade:
    redis = _redis(env)
    flags = FlagService(env.settings, env.factory, redis)  # not started: the coded defaults (rounding half_up)
    container = SimpleNamespace(settings=env.settings, session_factory=env.factory, redis=redis, flags=flags)
    return CheckoutFacade(container, faults=faults)  # type: ignore[arg-type]


def _redis(env: Env) -> Any:
    return fakeredis.aioredis.FakeRedis(server=env.app.redis_server)


async def test_wallet_spent_before_the_debit_compensates(env: Env) -> None:
    b = await shopper(env, wallet=29_900)
    f = facade(env, Spend(env, b, SagaState.STOCK_RESERVED))
    status, body = await f.checkout(
        b.customer_id,
        "key-wallet-0008",
        address_id=None,
        payment_method=PaymentMethod.WALLET,
        pricing_hash=await shown_hash(env.app, b),
    )
    await f.gateway.aclose()
    assert status == 409 and body["errors"][0]["code"] == "INSUFFICIENT_WALLET_BALANCE"
    assert await db_val(env.app.db, "SELECT failure FROM checkout_sagas") == "INSUFFICIENT_WALLET_BALANCE"
    assert await db_val(env.app.db, "SELECT count(*) FROM ledger_entries WHERE kind = 'ORDER_PAYMENT'") == 0
    await env.clean()


async def test_a_crash_after_the_debit_never_debits_twice(env: Env) -> None:
    b = await shopper(env, wallet=29_900)
    shown = await shown_hash(env.app, b)
    f = facade(env, Spend(env, b, SagaState.COUPON_RESERVED, crash_after=True))
    with pytest.raises(Exception, match="still being processed"):
        await f.checkout(
            b.customer_id, "key-wallet-0009", address_id=None, payment_method=PaymentMethod.WALLET, pricing_hash=shown
        )
    assert await db_val(env.app.db, "SELECT state FROM checkout_sagas") == "WALLET_DEBITED"
    status, _ = await f.checkout(  # the client retries with the SAME key: the saga resumes after the debit
        b.customer_id, "key-wallet-0009", address_id=None, payment_method=PaymentMethod.WALLET, pricing_hash=shown
    )
    await f.gateway.aclose()
    assert status == 201
    assert await db_val(env.app.db, "SELECT count(*) FROM ledger_entries WHERE kind = 'ORDER_PAYMENT'") == 1
    assert await env.balance(b) == 0
    await env.clean(str(await db_val(env.app.db, "SELECT id FROM orders")))
