"""Coupon reserve / redeem / release on real Postgres under concurrency. Every buyer runs on its OWN pooled connection
(pool >= concurrency) so the row lock is really contended. After each scenario the denormalized counters must equal a
recount from coupon_redemptions (verify_counters -> no drift). Time moves through the DATABASE (expires_at set in the
past), never by freezing an app clock.

Covered: 50 distinct buyers vs limit 10 (exactly 10), 50 attempts by one customer vs per-user limit 2 (exactly 2),
concurrent idempotent replay (one row), lazy expiry release, bulk expiry sweep, release restores availability, the
three redeem-of-expired-hold outcomes, lock timeout -> COUPON_BUSY (503) with SET LOCAL not leaking."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import asyncpg
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from app.common.static_data.coupons import ENGINE_VERSION, ReleaseReason
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.modules.coupons.errors import (
    CouponBusyError,
    CouponLimitReachedError,
    CouponRedemptionStateError,
)
from app.modules.coupons.maintenance import release_expired_all, verify_counters
from app.modules.coupons.models import CouponRedemption
from app.modules.coupons.redemption import CouponRedemptionService, ReserveRequest
from tests.conftest import DbApp, make_settings
from tests.integration.auth_helpers import db_fetch
from tests.integration.coupon_support import insert_coupon, insert_customers, sql

pytestmark = pytest.mark.db
BUYERS = 50
T = TypeVar("T")


@dataclass
class Env:
    db: Any
    factory: async_sessionmaker[AsyncSession]
    settings: Settings

    async def step(self, fn: Callable[[CouponRedemptionService], Awaitable[T]], **overrides: Any) -> T:
        """One transaction: run the service call, then COMMIT (the caller owns the commit)."""
        settings = self.settings.model_copy(update=overrides) if overrides else self.settings
        async with UnitOfWork(self.factory) as uow:
            result = await fn(CouponRedemptionService(uow, settings))
            await uow.commit()
            return result

    async def reserve(self, coupon_id: uuid.UUID, customer_id: uuid.UUID, key: str, **overrides: Any) -> Any:
        return await self.step(lambda svc: svc.reserve(request(coupon_id, customer_id, key)), **overrides)

    async def redeem(self, redemption_id: uuid.UUID) -> CouponRedemption:
        return await self.step(lambda svc: svc.redeem(redemption_id))

    async def release(self, redemption_id: uuid.UUID) -> CouponRedemption:
        return await self.step(lambda svc: svc.release(redemption_id))

    async def counters(self, coupon_id: uuid.UUID) -> tuple[int, int]:
        row = (await db_fetch(self.db, "SELECT reserved_count, redeemed_count FROM coupons WHERE id = $1", coupon_id))[
            0
        ]
        return int(row["reserved_count"]), int(row["redeemed_count"])

    async def assert_no_drift(self) -> None:
        assert await verify_counters(self.factory, self.settings) == []


def request(coupon_id: uuid.UUID, customer_id: uuid.UUID, key: str) -> ReserveRequest:
    return ReserveRequest(
        coupon_id=coupon_id,
        customer_id=customer_id,
        order_ref=f"ORD-{key}",
        idempotency_key=key,
        item_discount_paise=1000,
        delivery_discount_paise=0,
        engine_version=ENGINE_VERSION,
        rounding_strategy="half_up",
    )


@pytest.fixture
async def env(db_app: DbApp) -> AsyncIterator[Env]:
    """`db_app` truncates the tables; buyers get their own engine with pool >= concurrency."""
    engine = create_async_engine(db_app.db.app_url, pool_size=BUYERS + 5, max_overflow=0)
    settings = make_settings(DATABASE_URL=db_app.db.app_url, COUPON_LOCK_TIMEOUT_MS=15000)
    try:
        yield Env(db_app.db, async_sessionmaker(engine, expire_on_commit=False), settings)
    finally:
        await engine.dispose()


async def _outcome(awaitable: Awaitable[Any]) -> str:
    try:
        await awaitable
    except CouponLimitReachedError:
        return "limit"
    except CouponBusyError:
        return "busy"
    return "reserved"


async def _expire(db: Any, redemption_id: uuid.UUID) -> None:
    """Move time through the database: the hold's expiry is now in the past (DB clock)."""
    await sql(db, "UPDATE coupon_redemptions SET expires_at = now() - interval '1 second' WHERE id = $1", redemption_id)


# ---------------------------------------------------------------- the race
async def test_50_distinct_buyers_against_limit_10_get_exactly_10(env: Env) -> None:
    coupon = await insert_coupon(env.db, "RACE10", total_usage_limit=10)
    buyers = await insert_customers(env.db, BUYERS)
    results = Counter(await asyncio.gather(*(_outcome(env.reserve(coupon, c, f"k-{i}")) for i, c in enumerate(buyers))))
    print(f"\n50 distinct buyers, limit 10 -> {dict(results)}")  # noqa: T201 - shown in the verification run
    assert results == {"reserved": 10, "limit": 40}
    assert await env.counters(coupon) == (10, 0)
    rows = await db_fetch(env.db, "SELECT count(*) AS n FROM coupon_redemptions WHERE state = 'RESERVED'")
    assert rows[0]["n"] == 10
    await env.assert_no_drift()

    # all 10 winners pay concurrently -> 10 REDEEMED, 0 held
    held = await db_fetch(env.db, "SELECT id FROM coupon_redemptions WHERE state = 'RESERVED'")
    await asyncio.gather(*(env.redeem(r["id"]) for r in held))
    assert await env.counters(coupon) == (0, 10)
    await env.assert_no_drift()


async def test_50_attempts_by_one_customer_respect_the_per_user_limit(env: Env) -> None:
    coupon = await insert_coupon(env.db, "PERUSER2", per_user_limit=2, total_usage_limit=10)
    (buyer,) = await insert_customers(env.db, 1)
    results = Counter(await asyncio.gather(*(_outcome(env.reserve(coupon, buyer, f"k-{i}")) for i in range(BUYERS))))
    print(f"\n50 attempts by one customer, per-user limit 2 -> {dict(results)}")  # noqa: T201 - shown in verification
    assert results == {"reserved": 2, "limit": 48}
    assert await env.counters(coupon) == (2, 0)
    await env.assert_no_drift()


async def test_concurrent_replays_of_one_key_create_one_reservation(env: Env) -> None:
    coupon = await insert_coupon(env.db, "REPLAY1", total_usage_limit=5)
    (buyer,) = await insert_customers(env.db, 1)
    redemptions: list[CouponRedemption] = await asyncio.gather(
        *(env.reserve(coupon, buyer, "same-key") for _ in range(20))
    )
    assert len({r.id for r in redemptions}) == 1
    assert await env.counters(coupon) == (1, 0)
    await env.assert_no_drift()
    (other,) = await insert_customers(env.db, 1)
    with pytest.raises(CouponRedemptionStateError):  # a key is bound to its customer
        await env.reserve(coupon, other, "same-key")


# ---------------------------------------------------------------- expiry + release
async def test_expired_hold_is_released_lazily_by_the_next_reserve(env: Env) -> None:
    coupon = await insert_coupon(env.db, "EXPIRY1", total_usage_limit=1)
    a, b = await insert_customers(env.db, 2)
    held = await env.reserve(coupon, a, "a-1")
    assert await _outcome(env.reserve(coupon, b, "b-1")) == "limit"
    await _expire(env.db, held.id)
    assert await _outcome(env.reserve(coupon, b, "b-2")) == "reserved"
    row = (await db_fetch(env.db, "SELECT state, release_reason FROM coupon_redemptions WHERE id = $1", held.id))[0]
    assert (row["state"], row["release_reason"]) == ("RELEASED", "EXPIRED")
    assert await env.counters(coupon) == (1, 0)
    await env.assert_no_drift()


async def test_expiry_sweep_releases_every_expired_hold(env: Env) -> None:
    c1 = await insert_coupon(env.db, "SWEEP1")
    c2 = await insert_coupon(env.db, "SWEEP2")
    a, b = await insert_customers(env.db, 2)
    held = [await env.reserve(coupon, buyer, key) for coupon, buyer, key in ((c1, a, "1"), (c1, b, "2"), (c2, a, "3"))]
    await env.reserve(c2, b, "4")  # still valid: must survive the sweep
    for redemption in held:  # expire AFTER reserving: a reserve would otherwise release them lazily first
        await _expire(env.db, redemption.id)
    assert await release_expired_all(env.factory, env.settings) == 3
    assert await env.counters(c1) == (0, 0) and await env.counters(c2) == (1, 0)
    assert await release_expired_all(env.factory, env.settings) == 0
    await env.assert_no_drift()


async def test_release_restores_availability_and_is_idempotent(env: Env) -> None:
    coupon = await insert_coupon(env.db, "RELEASE1", total_usage_limit=1)
    a, b = await insert_customers(env.db, 2)
    held = await env.reserve(coupon, a, "a-1")
    assert await _outcome(env.reserve(coupon, b, "b-1")) == "limit"
    for _ in range(2):  # second release is a no-op
        released = await env.release(held.id)
        assert released.state == "RELEASED" and released.release_reason == "COMPENSATION"
        assert await env.counters(coupon) == (0, 0)
    assert await _outcome(env.reserve(coupon, b, "b-2")) == "reserved"
    await env.assert_no_drift()


# ---------------------------------------------------------------- redeem of an expired hold
async def test_redeem_of_expired_hold_reacquires_within_the_limit(env: Env) -> None:
    coupon = await insert_coupon(env.db, "REACQ1", total_usage_limit=2)
    (a,) = await insert_customers(env.db, 1)
    held = await env.reserve(coupon, a, "a-1")
    await _expire(env.db, held.id)
    redeemed = await env.redeem(held.id)
    assert (redeemed.state, redeemed.over_limit, redeemed.release_reason) == ("REDEEMED", False, None)
    assert redeemed.redeemed_at is not None
    assert await env.counters(coupon) == (0, 1)
    await env.assert_no_drift()


async def test_redeem_of_expired_hold_is_honoured_over_the_limit_with_metric_and_warn(env: Env) -> None:
    coupon = await insert_coupon(env.db, "HONOUR1", total_usage_limit=1)
    a, b = await insert_customers(env.db, 2)
    held = await env.reserve(coupon, a, "a-1")
    await _expire(env.db, held.id)
    await env.reserve(coupon, b, "b-1")  # B takes the only slot while A's payment was still in flight
    before = REGISTRY.get_sample_value("coupon_over_limit_redemptions_total") or 0.0
    with capture_logs() as logs:
        redeemed = await env.redeem(held.id)
    assert (redeemed.state, redeemed.over_limit) == ("REDEEMED", True)  # paid order honoured
    assert (REGISTRY.get_sample_value("coupon_over_limit_redemptions_total") or 0.0) == before + 1
    warns = [e for e in logs if e["event"] == "coupon.redeemed_over_limit"]
    assert len(warns) == 1 and warns[0]["log_level"] == "warning" and warns[0]["total_full"] is True
    assert await env.counters(coupon) == (1, 1)  # B's hold + A's honoured use (2 > limit 1, recorded as such)
    await env.assert_no_drift()


async def test_redeem_after_a_cancellation_release_is_rejected(env: Env) -> None:
    coupon = await insert_coupon(env.db, "CANCEL1", total_usage_limit=5)
    (a,) = await insert_customers(env.db, 1)
    live = await env.reserve(coupon, a, "a-1")
    await env.release(live.id)
    expired = await env.reserve(coupon, a, "a-2")
    await _expire(env.db, expired.id)
    await env.release(expired.id)  # order failed after the hold expired: real reason recorded
    for rid in (live.id, expired.id):
        with pytest.raises(CouponRedemptionStateError) as err:
            await env.redeem(rid)
        assert err.value.http_status == 409 and err.value.code == "COUPON_REDEMPTION_STATE"
    rows = await db_fetch(env.db, "SELECT state, release_reason FROM coupon_redemptions ORDER BY reserved_at")
    assert [(r["state"], r["release_reason"]) for r in rows] == [("RELEASED", ReleaseReason.COMPENSATION.value)] * 2
    assert await env.counters(coupon) == (0, 0)
    await env.assert_no_drift()


# ---------------------------------------------------------------- lock timeout
async def test_lock_timeout_gives_coupon_busy_and_set_local_does_not_leak(db_app: DbApp) -> None:
    coupon = await insert_coupon(db_app.db, "HOTROW1", total_usage_limit=5)
    (a,) = await insert_customers(db_app.db, 1)
    # ONE pooled connection, so the request after the timeout reuses the very connection that ran SET LOCAL.
    engine = create_async_engine(db_app.db.app_url, pool_size=1, max_overflow=0)
    env = Env(
        db_app.db,
        async_sessionmaker(engine, expire_on_commit=False),
        make_settings(DATABASE_URL=db_app.db.app_url, COUPON_LOCK_TIMEOUT_MS=300),
    )
    async with env.factory() as session:  # the role/database default (compose sets one for the app role)
        baseline = (await session.execute(text("SHOW lock_timeout"))).scalar_one()
    holder = await asyncpg.connect(db_app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute("SELECT id FROM coupons WHERE id = $1 FOR UPDATE", coupon)  # another checkout holds it
        with pytest.raises(CouponBusyError) as err:
            await env.reserve(coupon, a, "a-1")
        assert err.value.http_status == 503 and err.value.code == "COUPON_BUSY"
        assert err.value.headers == {"Retry-After": "1"}
        await tx.rollback()
        assert await env.counters(coupon) == (0, 0)  # nothing was written

        async with env.factory() as session:  # same pooled connection: the 300 ms timeout must be gone
            assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == baseline != "300ms"
        await env.reserve(coupon, a, "a-2")  # and the coupon works again
        async with env.factory() as session:
            assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == baseline
        assert await env.counters(coupon) == (1, 0)
        await env.assert_no_drift()
    finally:
        await holder.close()
        await engine.dispose()


# ---------------------------------------------------------------- counter verifier (scripts/verify_coupon_counters.py)
async def test_counter_verifier_reports_drift_and_fixes_it_under_the_lock(env: Env) -> None:
    good = await insert_coupon(env.db, "GOODCNT", total_usage_limit=10)
    bad = await insert_coupon(env.db, "BADCNT", total_usage_limit=10)
    a, b = await insert_customers(env.db, 2)
    for coupon in (good, bad):
        await env.reserve(coupon, a, f"{coupon}-a")
        held = await env.reserve(coupon, b, f"{coupon}-b")
        await env.redeem(held.id)
    await env.assert_no_drift()

    # A manual "fix" / partial restore corrupts one coupon's counters.
    await sql(env.db, "UPDATE coupons SET reserved_count = 7, redeemed_count = 0 WHERE id = $1", bad)
    drift = await verify_counters(env.factory, env.settings)
    assert [(d.code, d.stored_reserved, d.actual_reserved, d.stored_redeemed, d.actual_redeemed) for d in drift] == [
        ("BADCNT", 7, 1, 0, 1)
    ]
    assert await env.counters(bad) == (7, 0)  # report-only by default

    fixed = await verify_counters(env.factory, env.settings, fix=True)
    assert [d.code for d in fixed] == ["BADCNT"]
    assert await env.counters(bad) == (1, 1) and await env.counters(good) == (1, 1)
    await env.assert_no_drift()


async def test_reserve_counts_the_deleted_accounts_linked_to_the_identity(env: Env) -> None:
    """5a-1: a per-user limit used up by a deleted account of the same phone stays used up at RESERVE too."""
    coupon = await insert_coupon(env.db, "ONCE5A", per_user_limit=1)
    old, new = await insert_customers(env.db, 2)
    used = await env.reserve(coupon, old, "k-old")
    await env.redeem(used.id)
    with pytest.raises(CouponLimitReachedError):  # the old account itself is at its limit
        await env.reserve(coupon, old, "k-old-2")
    assert (await env.reserve(coupon, new, "k-new-unlinked")).state == "RESERVED"  # unlinked: a different person
    other = (await insert_customers(env.db, 1))[0]
    await sql(env.db, "UPDATE customers SET linked_customer_ids = ARRAY[$1::uuid] WHERE id = $2", old, other)
    with pytest.raises(CouponLimitReachedError):  # linked: the same identity, the old use counts
        await env.reserve(coupon, other, "k-linked")
