"""
Checkout saga at service level (5b-1): failure injection before / after EVERY step's COMMIT (resumed by a same-key
retry AND by the recovery job), compensation (release coupon + stock) with injected crashes, deadlines, the coupon
race (50 buyers, limit 10), double submit with different keys and with the same key, and a Redis outage
(fail-open lock: the database alone still allows ONE order).
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from app.common.static_data.checkout import PaymentEventType, SagaState
from app.common.static_data.kafka_topics import Topic
from app.common.static_data.payment_methods import PaymentMethod
from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.uow import UnitOfWork
from app.messaging.base_consumer import InboundRecord, Outcome
from app.messaging.outbox import OutboxEvent
from app.messaging.outbox_publisher import to_envelope
from app.modules.cart.service import CartService, Owner
from app.modules.checkout.facade import CheckoutFacade
from app.modules.checkout.recovery import resume_stuck
from app.modules.flags.service import FlagService
from app.modules.payments.consumer import PaymentEventsConsumer
from app.modules.payments.service import record_notification
from tests.conftest import DbApp, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.coupon_support import Shop, insert_coupon, insert_customers, sql
from tests.integration.test_cart_pricing import priced_shop

pytestmark = pytest.mark.db
STEPS = [SagaState.PRICED, SagaState.STOCK_RESERVED, SagaState.COUPON_RESERVED, SagaState.ORDER_PLACED]


class Crash(Exception):  # noqa: N818 - a simulated process death
    pass


class CrashOnce:
    """FaultInjector: crash ONCE at (state, before|after commit)."""

    def __init__(self, state: SagaState, when: str, action: Callable[[], Awaitable[None]] | None = None) -> None:
        self.state, self.when, self.action, self.fired = state, when, action, False

    async def _maybe(self, state: SagaState, when: str) -> None:
        if not self.fired and state == self.state and when == self.when:
            self.fired = True
            if self.action is not None:
                await self.action()
                return
            raise Crash(f"{when} commit of {state}")

    async def before_commit(self, state: SagaState) -> None:
        await self._maybe(state, "before")

    async def after_commit(self, state: SagaState) -> None:
        await self._maybe(state, "after")


class BrokenRedis:
    """Redis is down: every call fails like a refused connection."""

    async def set(self, *a: Any, **k: Any) -> Any:
        raise RedisConnectionError("down")

    async def eval(self, *a: Any, **k: Any) -> Any:
        raise RedisConnectionError("down")


@dataclass
class Env:
    app: DbApp
    shop: Shop
    factory: Any
    facade: Callable[..., CheckoutFacade]
    settings: Settings
    cart: Callable[..., Awaitable[Any]]


@pytest.fixture
async def env(db_app: DbApp) -> AsyncIterator[Env]:
    s = await priced_shop(db_app)
    engine = create_async_engine(db_app.db.app_url, pool_size=60, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = make_settings(DATABASE_URL=db_app.db.app_url)
    flags = FlagService(settings, factory, fakeredis.aioredis.FakeRedis(server=db_app.redis_server))

    containers: list[Any] = []

    def container(redis: Any = None) -> Any:
        containers.append(made := _container(redis))
        return made

    def _container(redis: Any = None) -> Any:
        return SimpleNamespace(
            settings=settings,
            session_factory=factory,
            redis=redis or fakeredis.aioredis.FakeRedis(server=db_app.redis_server),
            flags=flags,
        )

    def facade(faults: Any = None, redis: Any = None) -> CheckoutFacade:
        return CheckoutFacade(container(redis), faults=faults)

    async def cart(method: str, *args: Any, **kwargs: Any) -> Any:
        async with UnitOfWork(factory) as uow:
            return await getattr(CartService(uow, container()), method)(*args, **kwargs)

    try:
        yield Env(db_app, s, factory, facade, settings, cart)
    finally:
        for made in containers:  # each facade built a guarded gateway owning the mock's pool
            gateway = getattr(made, "payment_gateway", None)
            if gateway is not None:
                await gateway.aclose()
        await engine.dispose()


async def buyers(env: Env, n: int, *, coupon: str | None = None) -> list[tuple[uuid.UUID, str]]:
    """n customers, each with a default address inside the zone, 1 biryani in the cart (+ coupon); -> (id, hash)."""
    ids = await insert_customers(env.app.db, n)
    await sql(
        env.app.db,
        "INSERT INTO customer_addresses (id, customer_id, label, line1, city, pincode, state_code, location,"
        " is_default)"
        " SELECT gen_random_uuid(), c, 'Home', '1 Test Road', 'Bengaluru', '560034', '29',"
        " ST_SetSRID(ST_MakePoint(77.6412, 12.9719), 4326)::geography, true FROM unnest($1::uuid[]) c",
        ids,
    )
    out = []
    for cid in ids:
        await env.cart(
            "add_item",
            Owner.customer(cid),
            outlet_id=uuid.UUID(env.shop.outlet),
            variant_id=uuid.UUID(env.shop.biryani_small),
            qty=1,
            replace_cart=False,
        )
        if coupon:
            await sql(
                env.app.db,
                "UPDATE carts SET applied_coupon_id = (SELECT id FROM coupons WHERE code = $1) WHERE customer_id = $2",
                coupon,
                cid,
            )
        view = await env.cart("view", Owner.customer(cid))
        assert view.pricing is not None and view.pricing.checkout_ready, view.pricing
        out.append((cid, view.pricing.pricing_hash))
    return out


async def place(fac: CheckoutFacade, cid: uuid.UUID, key: str, shown: str) -> tuple[int, dict[str, Any]]:
    return await fac.checkout(cid, key, address_id=None, payment_method=PaymentMethod.COD, pricing_hash=shown)


async def outcome(fac: CheckoutFacade, cid: uuid.UUID, key: str, shown: str, *, retry_503: int = 0) -> str:
    """The final answer a client sees; `retry_503` = how often it retries a 503 with the SAME key (as documented)."""
    for attempt in range(retry_503 + 1):
        try:
            status, body = await place(fac, cid, key, shown)
        except AppError as exc:
            if exc.http_status == 503 and attempt < retry_503:
                continue
            return str(exc.code)
        return "201" if status == 201 else str(body["errors"][0]["code"])
    raise AssertionError("unreachable")


async def ledger(env: Env, coupon_id: uuid.UUID | None = None) -> dict[str, Any]:
    db = env.app.db
    out: dict[str, Any] = {
        "orders": await db_val(db, "SELECT count(*) FROM orders"),
        "items": await db_val(db, "SELECT count(*) FROM order_items"),
        "events": await db_val(db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderPlaced'"),
        "sagas": [r["state"] for r in await db_rows(db, "SELECT state FROM checkout_sagas ORDER BY created_at")],
    }
    if coupon_id is not None:
        row = (await db_rows(db, "SELECT reserved_count, redeemed_count FROM coupons WHERE id = $1", coupon_id))[0]
        out["coupon"] = (row["reserved_count"], row["redeemed_count"])
        out["redemptions"] = sorted(
            r["state"]
            for r in await db_rows(db, "SELECT state FROM coupon_redemptions WHERE coupon_id = $1", coupon_id)
        )
    return out


async def age_sagas(env: Env) -> None:
    """Make every live saga look stuck to the recovery job (instead of waiting CHECKOUT_STEP_STUCK_S)."""
    await sql(env.app.db, "UPDATE checkout_sagas SET updated_at = now() - interval '1 hour'")


# ---------------------------------------------------------------- failure injection on the forward path
@pytest.mark.parametrize("resume", ["retry", "recovery"])
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("step", STEPS, ids=lambda s: s.value)
async def test_crash_at_every_step_still_gives_exactly_one_order(
    env: Env, step: SagaState, when: str, resume: str
) -> None:
    coupon_id = await insert_coupon(env.app.db, "TENOFF")
    ((cid, shown),) = await buyers(env, 1, coupon="TENOFF")
    with pytest.raises(AppError) as crashed:
        await place(env.facade(CrashOnce(step, when)), cid, "key-crash-000001", shown)
    assert crashed.value.http_status == 503 and crashed.value.headers == {"Retry-After": "2"}

    if resume == "recovery":
        await age_sagas(env)
        report = await resume_stuck(env.factory, env.settings)
        # a crash AFTER the last commit leaves nothing to recover (the saga is already COMPLETED)
        expected = {} if (step, when) == (SagaState.ORDER_PLACED, "after") else {"COMPLETED": 1}
        assert report.finished == expected and report.errors == 0
    status, body = await place(env.facade(), cid, "key-crash-000001", shown)  # same key: resume or replay
    assert status == 201, body
    again = await place(env.facade(), cid, "key-crash-000001", shown)
    assert again == (status, body)  # replay, identical
    assert await ledger(env, coupon_id) == {
        "orders": 1,
        "items": 1,
        "events": 1,
        "sagas": ["COMPLETED"],
        "coupon": (0, 1),
        "redemptions": ["REDEEMED"],
    }


# ---------------------------------------------------------------- compensation (with crashes inside it)
@pytest.mark.parametrize("when", [None, "before", "after"], ids=lambda w: w or "no_crash")
async def test_cart_changed_mid_saga_compensates_and_releases_the_coupon(env: Env, when: str | None) -> None:
    coupon_id = await insert_coupon(env.app.db, "TENOFF")
    ((cid, shown),) = await buyers(env, 1, coupon="TENOFF")

    async def edit_cart() -> None:  # the customer adds an item in another tab after the coupon was reserved
        await sql(env.app.db, "UPDATE carts SET version = version + 1 WHERE customer_id = $1", cid)

    class Faults(CrashOnce):
        def __init__(self) -> None:
            super().__init__(SagaState.STOCK_RESERVED, "after", edit_cart)
            self.compensation = CrashOnce(SagaState.COMPENSATING, when) if when else None

        async def before_commit(self, state: SagaState) -> None:
            await super().before_commit(state)
            if self.compensation:
                await self.compensation.before_commit(state)

        async def after_commit(self, state: SagaState) -> None:
            await super().after_commit(state)
            if self.compensation:
                await self.compensation.after_commit(state)

    first = await outcome(env.facade(Faults()), cid, "key-comp-000001", shown)
    assert first == ("CART_CHANGED" if when is None else "SERVICE_UNAVAILABLE")
    if when is not None:
        assert await outcome(env.facade(), cid, "key-comp-000001", shown) == "CART_CHANGED"
    assert await outcome(env.facade(), cid, "key-comp-000001", shown) == "CART_CHANGED"  # stored answer
    state = await ledger(env, coupon_id)
    assert state == {
        "orders": 0,
        "items": 0,
        "events": 0,
        "sagas": ["FAILED"],
        "coupon": (0, 0),
        "redemptions": ["RELEASED"],
    }
    assert await db_val(env.app.db, "SELECT failure FROM checkout_sagas") == "CART_CHANGED"
    assert await db_val(env.app.db, "SELECT status FROM carts WHERE customer_id = $1", cid) == "ACTIVE"


async def test_past_the_deadline_recovery_compensates_but_never_undoes_a_placed_order(env: Env) -> None:
    coupon_id = await insert_coupon(env.app.db, "TENOFF")
    (one, two) = await buyers(env, 2, coupon="TENOFF")
    # saga 1 stops right after reserving the coupon; saga 2 stops right after placing its order
    await outcome(env.facade(CrashOnce(SagaState.STOCK_RESERVED, "after")), one[0], "key-dead-000001", one[1])
    await outcome(env.facade(CrashOnce(SagaState.COUPON_RESERVED, "after")), two[0], "key-dead-000002", two[1])
    await age_sagas(env)
    await sql(env.app.db, "UPDATE checkout_sagas SET deadline_at = now() - interval '1 second'")
    report = await resume_stuck(env.factory, env.settings)
    assert report.finished == {"FAILED": 1, "COMPLETED": 1}
    states = {
        r["customer_id"]: (r["state"], r["failure"])
        for r in await db_rows(env.app.db, "SELECT customer_id, state, failure FROM checkout_sagas")
    }
    assert states == {one[0]: ("FAILED", "DEADLINE_EXCEEDED"), two[0]: ("COMPLETED", None)}
    assert await outcome(env.facade(), one[0], "key-dead-000001", one[1]) == "CHECKOUT_FAILED"
    assert await outcome(env.facade(), two[0], "key-dead-000002", two[1]) == "201"
    led = await ledger(env, coupon_id)
    assert (led["orders"], led["coupon"], led["redemptions"]) == (1, (0, 1), ["REDEEMED", "RELEASED"])


# ---------------------------------------------------------------- concurrency
async def test_fifty_buyers_race_for_ten_coupon_uses(env: Env) -> None:
    """Everyone was shown the discounted price; only 10 uses exist. Exactly 10 discounted orders; nobody gets an
    order at a price they did not confirm (the rest: COUPON_LIMIT_REACHED in the saga, or PRICE_CHANGED)."""
    coupon_id = await insert_coupon(env.app.db, "TENUSES", total_usage_limit=10)
    people = await buyers(env, 50, coupon="TENUSES")
    fac = env.facade()
    with capture_logs() as logs:
        results = await asyncio.gather(
            *(outcome(fac, cid, f"key-race-{i:06d}", h, retry_503=5) for i, (cid, h) in enumerate(people))
        )
    tally = Counter(results)
    retries = Counter(e["reason"] for e in logs if e["event"] == "checkout.saga_step_retry")
    print(f"\n50 buyers, 10 uses -> {dict(tally)}; transient step retries: {dict(retries)}")  # noqa: T201
    # retries absorb lock waits on the hot coupon row, but a DEADLOCK means a lock-order bug (it was one: the
    # order's FK KEY SHARE taken before the redeem's FOR UPDATE); retrying must never hide it
    assert retries["deadlock_detected"] == 0, retries
    assert tally["201"] == 10, tally
    assert set(tally) <= {"201", "COUPON_LIMIT_REACHED", "PRICE_CHANGED"}, tally
    led = await ledger(env, coupon_id)
    assert led["orders"] == 10 and led["coupon"] == (0, 10)
    assert await db_val(env.app.db, "SELECT count(*) FROM orders WHERE coupon_code IS NULL") == 0


@pytest.mark.parametrize("redis_down", [False, True], ids=["redis_up", "redis_down"])
async def test_double_submit_with_different_keys_gives_one_order(env: Env, redis_down: bool) -> None:
    ((cid, shown),) = await buyers(env, 1)
    fac = env.facade(redis=BrokenRedis() if redis_down else None)
    results = await asyncio.gather(*(outcome(fac, cid, f"key-double-{i:05d}", shown) for i in range(8)))
    tally = Counter(results)
    assert tally["201"] == 1, tally
    # losers: the lock (Redis up), or the database (cart already checked out / changed) when Redis is down
    assert set(tally) - {"201"} <= {"CHECKOUT_IN_PROGRESS", "CART_EMPTY", "CART_CHANGED"}, tally
    assert (await ledger(env))["orders"] == 1


async def test_same_key_sent_concurrently_gives_one_order(env: Env) -> None:
    ((cid, shown),) = await buyers(env, 1)
    fac = env.facade()
    results = await asyncio.gather(*(outcome(fac, cid, "key-same-000001", shown) for _ in range(8)))
    tally = Counter(results)
    # losers: IDEMPOTENCY_IN_PROGRESS if the winner's key row already exists, CHECKOUT_IN_PROGRESS if they hit the
    # lock before it was inserted (the key is still unknown then); both say "retry the same key"
    assert tally["201"] >= 1 and set(tally) <= {"201", "IDEMPOTENCY_IN_PROGRESS", "CHECKOUT_IN_PROGRESS"}, tally
    assert (await ledger(env))["orders"] == 1
    assert await outcome(fac, cid, "key-same-000001", shown) == "201"  # afterwards: the stored answer


# ---------------------------------------------------------------- 5b-2: failure injection on the ONLINE path
@pytest.mark.parametrize("resume", ["retry", "recovery"])
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("step", [SagaState.COUPON_RESERVED, SagaState.PAYMENT_CAPTURED], ids=lambda s: s.value)
async def test_online_crash_at_every_step_still_gives_one_intent_and_one_order(
    env: Env, step: SagaState, when: str, resume: str
) -> None:
    """COUPON_RESERVED = the step that creates the payment intent; PAYMENT_CAPTURED = the paid placement (run by the
    payments consumer after the capture). A crash on either side of either commit: ONE intent at the provider, ONE
    order, the coupon redeemed once."""
    coupon_id = await insert_coupon(env.app.db, "TENOFF")
    ((cid, shown),) = await buyers(env, 1, coupon="TENOFF")
    key = "key-online-crash1"
    faults = CrashOnce(step, when)

    async def online(fac: CheckoutFacade) -> tuple[int, dict[str, Any]]:
        return await fac.checkout(cid, key, address_id=None, payment_method=PaymentMethod.ONLINE, pricing_hash=shown)

    if step is SagaState.COUPON_RESERVED:
        with pytest.raises(AppError):
            await online(env.facade(faults))
        await _resume(env, resume, online)
        status, body = await online(env.facade())
        assert status == 202, body
    else:
        status, body = await online(env.facade())
        assert status == 202, body
    # the customer pays on the provider's page; the notification reaches the consumer
    async with env.factory() as session:
        ref = await session.scalar(text("SELECT gateway_ref FROM payment_intents"))
    await sql(env.app.db, "UPDATE mock_gateway_payments SET status = 'CAPTURED' WHERE ref = $1", ref)
    async with UnitOfWork(env.factory) as uow:
        await record_notification(uow, "mock", ref, PaymentEventType.CAPTURED, None)
        await uow.commit()
    consumer = PaymentEventsConsumer(env.settings, None, session_factory=env.factory)
    if step is SagaState.PAYMENT_CAPTURED:
        consumer.runner.faults = faults  # the crash happens in the consumer's run of the paid placement
    outcomes = [await consumer.consume(to_envelope(row, "t"), _record(row)) for row in await _payment_rows(env)]
    assert outcomes == [Outcome.PROCESSED]
    if step is SagaState.PAYMENT_CAPTURED:
        # before the commit: paid but not placed; after it: placed, the 201 answer not stored yet
        expected = "PAYMENT_CAPTURED" if when == "before" else "ORDER_PLACED"
        assert await db_val(env.app.db, "SELECT state FROM checkout_sagas") == expected
        await _resume(env, resume, online)
    final = await online(env.facade())
    assert final[0] == 201, final
    led = await ledger(env, coupon_id)
    assert (led["orders"], led["events"], led["sagas"], led["coupon"], led["redemptions"]) == (
        1,
        1,
        ["COMPLETED"],
        (0, 1),
        ["REDEEMED"],
    )
    assert await db_val(env.app.db, "SELECT count(*) FROM mock_gateway_payments") == 1  # never a second intent
    assert await db_val(env.app.db, "SELECT count(*) FROM payment_intents") == 1
    await consumer.gateway.aclose()


async def _resume(env: Env, how: str, online: Any) -> None:
    if how == "retry":
        try:
            await online(env.facade())
        except AppError as exc:  # pragma: no cover - a retry after the crash must not fail
            raise AssertionError(exc.code) from exc
    else:
        await age_sagas(env)
        report = await resume_stuck(env.factory, env.settings)
        assert report.errors == 0, report


async def _payment_rows(env: Env) -> list[Any]:
    async with env.factory() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(OutboxEvent.topic == Topic.PAYMENTS_EVENTS.value).order_by(OutboxEvent.seq)
        )
        return list(rows.all())


def _record(row: Any) -> InboundRecord:
    return InboundRecord(topic=row.topic, partition=0, offset=row.seq, key=None, value=None, headers=[])


async def test_online_checkouts_never_starve_the_provider_of_connections(env: Env) -> None:
    """Regression (5b-2 benchmark): the saga step holds an app connection while it calls the provider. When the mock
    shared the app pool, N concurrent checkouts on an N-connection pool left it nothing -> provider "timeouts" ->
    breaker open -> 503s. The mock now owns its pool, like a real external system."""
    people = await buyers(env, 6)
    small = create_async_engine(env.app.db.app_url, pool_size=3, max_overflow=0, pool_timeout=30)
    tight = SimpleNamespace(
        settings=env.settings,
        session_factory=async_sessionmaker(small, expire_on_commit=False),
        redis=fakeredis.aioredis.FakeRedis(server=env.app.redis_server),
        flags=env.facade().container.flags,
        payment_gateway=None,
    )
    fac = CheckoutFacade(tight)  # type: ignore[arg-type]
    try:
        with capture_logs() as logs:
            results = await asyncio.gather(
                *(
                    fac.checkout(
                        cid, f"key-pool-{i:06d}", address_id=None, payment_method=PaymentMethod.ONLINE, pricing_hash=h
                    )
                    for i, (cid, h) in enumerate(people)
                )
            )
    finally:
        await fac.gateway.aclose()
        await small.dispose()
    assert [status for status, _ in results] == [202] * 6
    assert not [e for e in logs if e["event"] in ("payment.gateway_unavailable", "breaker.opened")]
