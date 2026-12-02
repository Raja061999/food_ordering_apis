"""
7a concurrency on Postgres, with REAL parallel transactions (one connection each):
  - two chefs never claim the same KOT (FOR UPDATE SKIP LOCKED), and nobody waits;
  - KOT numbers stay gap-free per outlet per day while creators race and some roll back (advisory lock + max + 1);
  - accept vs the customer's cancel / modify on the order row: exactly one outcome, never a modify after accept;
  - staff cancel vs a chef finishing a ticket (order -> kot lock order: no deadlock, consistent end state);
  - the auto-reject job vs an accept: one wins.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.core.container import AppContainer
from app.core.db import build_session_factory
from app.core.surfaces import Surface
from app.core.uow import UnitOfWork
from app.modules.auth.principal import Principal
from app.modules.kitchen.errors import StationAtCapacityError
from app.modules.kitchen.service import KitchenService
from app.modules.kitchen.tickets import create_for_order
from app.modules.orders.outlet import auto_reject_stale
from app.modules.rbac.effective import EffectivePermissions
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.cart_support import db_rows, db_val
from tests.integration.coupon_support import sql
from tests.integration.kitchen_support import Kitchen, accepted_with_kots, kitchen
from tests.integration.order_change_support import cancel as customer_cancel
from tests.integration.order_change_support import modify

pytestmark = pytest.mark.db


@dataclass
class Env:
    app: DbApp
    k: Kitchen
    factory: Any
    settings: Settings

    def service(self, uow: UnitOfWork, admin_id: uuid.UUID) -> KitchenService:
        actor = Principal(admin_id, Surface.ADMIN, uuid.uuid4(), "t", 2**31, 1)
        container = cast(AppContainer, SimpleNamespace(settings=self.settings))
        return KitchenService(uow, container, actor, EffectivePermissions(str(admin_id)))


@pytest.fixture
async def env(make_db_app: DbAppFactory) -> AsyncIterator[Env]:
    app = await make_db_app(RATE_LIMIT_AUTH=1000)
    k = await kitchen(app, chefs=[])
    engine = create_async_engine(app.db.app_url, pool_size=40, max_overflow=0)
    try:
        yield Env(app, k, build_session_factory(engine), make_settings(DATABASE_URL=app.db.app_url))
    finally:
        await engine.dispose()


async def chefs(env: Env, n: int) -> list[uuid.UUID]:
    """n on-shift chef profiles (staff rows inserted directly: no logins needed at service level)."""
    admins: list[uuid.UUID] = []
    for i in range(n):
        admin_id = uuid.uuid4()
        await sql(
            env.app.db,
            "INSERT INTO admin_users (id, email, name, password_hash, status) VALUES ($1, $2, 'Chef', 'x', 'ACTIVE')",
            admin_id,
            f"chef{i}-{admin_id.hex[:6]}@example.com",
        )
        await sql(
            env.app.db,
            "INSERT INTO chef_profiles (id, admin_user_id, outlet_id, on_shift) VALUES ($1, $2, $3, true)",
            uuid.uuid4(),
            admin_id,
            uuid.UUID(env.k.outlet),
        )
        admins.append(admin_id)
    return admins


async def clone_orders(app: DbApp, order_id: str, n: int, status: str) -> list[uuid.UUID]:
    """n copies of a placed order (new ids, no cart, own saga id) with its lines, in `status`. Test setup only."""
    conn = await asyncpg.connect(app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        cols = [
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'orders'"
                " ORDER BY ordinal_position"
            )
        ]
        rest = [c for c in cols if c not in ("id", "checkout_saga_id", "cart_id", "status")]
        item_cols = [
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'order_items'"
                " AND column_name <> 'order_id' ORDER BY ordinal_position"
            )
        ]
        ids = []
        for _ in range(n):
            new = uuid.uuid4()
            await conn.execute(
                f"INSERT INTO orders (id, checkout_saga_id, cart_id, status, {', '.join(rest)})"  # noqa: S608 - test
                f" SELECT $1, gen_random_uuid(), NULL, $3, {', '.join(rest)} FROM orders WHERE id = $2",
                new,
                uuid.UUID(order_id),
                status,
            )
            await conn.execute(
                f"INSERT INTO order_items (order_id, {', '.join(item_cols)})"  # noqa: S608 - test
                f" SELECT $1, {', '.join(item_cols)} FROM order_items WHERE order_id = $2",
                new,
                uuid.UUID(order_id),
            )
            ids.append(new)
    finally:
        await conn.close()
    return ids


# ---------------------------------------------------------------- SKIP LOCKED claim
async def test_two_chefs_never_claim_the_same_ticket(env: Env) -> None:
    placed = await env.k.place((env.k.shop.cola, 1))
    orders = await clone_orders(env.app, placed.order_id, 12, "CONFIRMED")
    settings = Settings.model_validate({**env.settings.model_dump(), "KITCHEN_AUTO_ASSIGN": False})
    for order_id in orders:
        async with UnitOfWork(env.factory) as uow:
            assert len(await create_for_order(uow, settings, order_id)) == 1
            await uow.commit()
    staff = await chefs(env, 8)
    start = asyncio.Event()

    async def claim(admin_id: uuid.UUID) -> uuid.UUID | None:
        await start.wait()
        async with UnitOfWork(env.factory) as uow:
            kot = await env.service(uow, admin_id).claim(outlet_id=uuid.UUID(env.k.outlet))
            return None if kot is None else kot.id

    tasks = [asyncio.create_task(claim(a)) for a in staff for _ in range(3)]  # 24 claims for 12 tickets
    start.set()
    got = await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
    claimed = [g for g in got if g is not None]
    assert len(claimed) == 12 and len(set(claimed)) == 12, got  # each ticket once, every ticket taken
    rows = await db_rows(env.app.db, "SELECT chef_id, version FROM kots")
    assert all(r["chef_id"] is not None and r["version"] == 2 for r in rows)  # assigned exactly once
    assert await db_val(env.app.db, "SELECT count(*) FROM audit_logs WHERE action = 'kot.claim'") == 24


async def test_a_claim_skips_a_ticket_another_chef_holds_instead_of_waiting(env: Env) -> None:
    """While one transaction holds the oldest ticket, a claim returns the NEXT one at once (SKIP LOCKED). With a
    plain FOR UPDATE it would wait for that transaction (and still serve the queue in the end, only slower)."""
    placed = await env.k.place((env.k.shop.cola, 1))
    orders = await clone_orders(env.app, placed.order_id, 2, "CONFIRMED")
    settings = Settings.model_validate({**env.settings.model_dump(), "KITCHEN_AUTO_ASSIGN": False})
    for order_id in orders:
        async with UnitOfWork(env.factory) as uow:
            await create_for_order(uow, settings, order_id)
            await uow.commit()
    (chef,) = await chefs(env, 1)
    oldest = await db_val(env.app.db, "SELECT id FROM kots ORDER BY kot_no LIMIT 1")
    holder = await asyncpg.connect(env.app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = holder.transaction()
        await tx.start()
        await holder.execute("SELECT id FROM kots WHERE id = $1 FOR UPDATE", oldest)  # a chef mid-claim
        async with UnitOfWork(env.factory) as uow:
            got = await asyncio.wait_for(env.service(uow, chef).claim(outlet_id=uuid.UUID(env.k.outlet)), timeout=3)
        assert got is not None and got.id != oldest  # the other ticket, without waiting for the holder
        await tx.rollback()
    finally:
        await holder.close()


# ---------------------------------------------------------------- gap-free numbering
class BoomError(Exception):
    pass


async def test_kot_numbers_stay_gap_free_while_creators_race_and_roll_back(env: Env) -> None:
    placed = await env.k.place((env.k.shop.cola, 1))
    orders = await clone_orders(env.app, placed.order_id, 24, "CONFIRMED")
    doomed = set(orders[::5])  # 5 creators fail AFTER taking a number: their numbers must be reused, not lost
    start = asyncio.Event()

    async def create(order_id: uuid.UUID) -> int:
        await start.wait()
        async with UnitOfWork(env.factory) as uow:
            made = await create_for_order(uow, env.settings, order_id)
            if order_id in doomed:
                raise BoomError()
            await uow.commit()
            return len(made)

    results = await asyncio.wait_for(_run(start, [create(o) for o in orders]), timeout=60)
    assert sum(isinstance(r, BoomError) for r in results) == len(doomed)
    numbers = [r["kot_no"] for r in await db_rows(env.app.db, "SELECT kot_no FROM kots ORDER BY kot_no")]
    assert numbers == list(range(1, len(orders) - len(doomed) + 1))  # 1..n: no gap, no duplicate
    # the failed ones, retried (a consumer redelivery), continue the sequence
    for order_id in doomed:
        async with UnitOfWork(env.factory) as uow:
            await create_for_order(uow, env.settings, order_id)
            await uow.commit()
    numbers = [r["kot_no"] for r in await db_rows(env.app.db, "SELECT kot_no FROM kots ORDER BY kot_no")]
    assert numbers == list(range(1, len(orders) + 1))


async def _run(start: asyncio.Event, coros: list[Any]) -> list[Any]:
    tasks = [asyncio.create_task(c) for c in coros]
    start.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------- accept vs the customer
@pytest.mark.parametrize("rounds", [4])
async def test_accept_racing_the_customers_cancel_has_exactly_one_outcome(env: Env, rounds: int) -> None:
    k = env.k
    for _ in range(rounds):
        placed = await k.place((k.shop.cola, 1))
        accept, cancel = await asyncio.gather(
            env.app.client.post(k.orders(f"/{placed.order_id}/accept"), headers=k.manager.headers, json={}),
            customer_cancel(env.app, placed),
        )
        codes = sorted([accept.status_code, cancel.status_code])
        assert codes == [200, 409], (accept.text, cancel.text)
        status = await k.status_of(placed.order_id)
        events = [
            r["event_type"]
            for r in await db_rows(
                env.app.db, "SELECT event_type FROM outbox_events WHERE aggregate_id = $1", placed.order_id
            )
        ]
        if accept.status_code == 200:
            assert status == "CONFIRMED" and "OrderCancelled" not in events
            assert cancel.json()["errors"][0]["code"] == "ORDER_NOT_CANCELLABLE"
        else:
            assert status == "CANCELLED" and "OrderConfirmed" not in events
            assert accept.json()["errors"][0]["code"] == "INVALID_STATE_TRANSITION"


async def test_accept_racing_a_modify_never_modifies_an_accepted_order(env: Env) -> None:
    k = env.k
    for _ in range(4):
        placed = await k.place((k.shop.cola, 1))
        accept, changed = await asyncio.gather(
            env.app.client.post(k.orders(f"/{placed.order_id}/accept"), headers=k.manager.headers, json={}),
            modify(env.app, placed, [(k.shop.cola, 2)]),
        )
        assert accept.status_code == 200, accept.text
        assert changed.status_code in (200, 409), changed.text
        log = await db_rows(
            env.app.db,
            "SELECT event_type, aggregate_version FROM outbox_events WHERE aggregate_id = $1 ORDER BY seq",
            placed.order_id,
        )
        kinds = [(r["event_type"], r["aggregate_version"]) for r in log]
        if changed.status_code == 200:  # the modify committed first: it is BEFORE the confirmation
            assert kinds == [("OrderPlaced", 1), ("OrderModified", 2), ("OrderConfirmed", 3)]
        else:
            assert changed.json()["errors"][0]["code"] == "ORDER_NOT_MODIFIABLE"
            assert kinds == [("OrderPlaced", 1), ("OrderConfirmed", 2)]


# ---------------------------------------------------------------- cancel vs done, auto-reject vs accept
async def test_staff_cancel_racing_a_chef_finishing_never_deadlocks(env: Env) -> None:
    k = env.k
    staff = await chefs(env, 1)
    for _ in range(4):
        placed, (ticket,) = await accepted_with_kots(k, (k.shop.cola, 1))
        kot_id = uuid.UUID(ticket["id"])
        async with UnitOfWork(env.factory) as uow:
            await env.service(uow, staff[0]).start(outlet_id=uuid.UUID(k.outlet), kot_id=kot_id, expected_version=None)

        async def done(kot_id: uuid.UUID) -> Any:
            async with UnitOfWork(env.factory) as uow:
                return await env.service(uow, staff[0]).done(
                    outlet_id=uuid.UUID(k.outlet), kot_id=kot_id, expected_version=None
                )

        cancel_call = env.app.client.post(
            k.orders(f"/{placed.order_id}/cancel"), headers=k.manager.headers, json={"reason": "OTHER"}
        )
        finished, cancelled = await asyncio.wait_for(
            asyncio.gather(done(kot_id), cancel_call, return_exceptions=True), timeout=20
        )
        assert isinstance(cancelled, httpx.Response), cancelled  # the HTTP call itself never raises
        kot = (await db_rows(env.app.db, "SELECT status FROM kots WHERE id = $1", kot_id))[0]["status"]
        order = await k.status_of(placed.order_id)
        if isinstance(finished, BaseException):  # the cancel won: the ticket was voided first, done refused
            assert (kot, order, cancelled.status_code) == ("VOID", "CANCELLED", 200), finished
            assert type(finished).__name__ == "InvalidKotTransitionError"
        else:  # done won: the order became READY, which staff can no longer cancel
            assert (kot, order, cancelled.status_code) == ("DONE", "READY", 409), cancelled.text


async def test_the_auto_reject_job_and_an_accept_never_both_win(env: Env) -> None:
    k = env.k
    for _ in range(4):
        placed = await k.place((k.shop.cola, 1))
        await sql(
            env.app.db,
            "UPDATE orders SET pending_at = now() - interval '11 minutes' WHERE id = $1",
            uuid.UUID(placed.order_id),
        )
        run, accept = await asyncio.gather(
            auto_reject_stale(env.factory, env.settings),
            env.app.client.post(k.orders(f"/{placed.order_id}/accept"), headers=k.manager.headers, json={}),
        )
        status = await k.status_of(placed.order_id)
        if accept.status_code == 200:
            assert status == "CONFIRMED" and run.rejected == 0 and run.skipped == 1
        else:
            assert status == "REJECTED" and run.rejected == 1 and accept.status_code == 409


# ---------------------------------------------------------------- 7b: the last capacity slot
async def test_two_chefs_racing_for_the_last_capacity_slot_one_wins(env: Env) -> None:
    placed = await env.k.place((env.k.shop.cola, 1))
    await sql(
        env.app.db,
        "INSERT INTO kitchen_stations (id, outlet_id, code, name, capacity) VALUES ($1, $2, 'MAINLINE', 'Line', 1)",
        uuid.uuid4(),
        uuid.UUID(env.k.outlet),
    )
    await sql(env.app.db, "UPDATE categories SET station_code = 'MAINLINE'")
    orders = await clone_orders(env.app, placed.order_id, 2, "CONFIRMED")
    settings = Settings.model_validate({**env.settings.model_dump(), "KITCHEN_AUTO_ASSIGN": False})
    tickets = []
    for order_id in orders:
        async with UnitOfWork(env.factory) as uow:
            (kot,) = await create_for_order(uow, settings, order_id)
            tickets.append(kot.id)
            await uow.commit()
    staff = await chefs(env, 2)
    start = asyncio.Event()

    async def begin(admin_id: uuid.UUID, kot_id: uuid.UUID) -> str:
        await start.wait()
        async with UnitOfWork(env.factory) as uow:
            try:
                await env.service(uow, admin_id).start(
                    outlet_id=uuid.UUID(env.k.outlet), kot_id=kot_id, expected_version=None
                )
            except StationAtCapacityError:
                return "full"
            return "started"

    results = await asyncio.wait_for(_run(start, [begin(a, t) for a, t in zip(staff, tickets, strict=True)]), 20)
    assert sorted(results) == ["full", "started"], results  # the station row lock serialises the last slot
    cooking = await db_val(env.app.db, "SELECT count(*) FROM kots WHERE status = 'IN_PROGRESS'")
    assert cooking == 1


async def test_a_start_waits_for_another_chef_mid_start_and_then_counts_their_ticket(env: Env) -> None:
    """Deterministic version of the race: a raw transaction plays "another chef mid-start" (station row locked, its
    ticket IN_PROGRESS, not committed). A start must WAIT for it (the station lock) and then see its ticket and refuse;
    without the lock it would count 0 committed tickets and start a second one."""
    placed = await env.k.place((env.k.shop.cola, 1))
    await sql(
        env.app.db,
        "INSERT INTO kitchen_stations (id, outlet_id, code, name, capacity) VALUES ($1, $2, 'LINE', 'Line', 1)",
        uuid.uuid4(),
        uuid.UUID(env.k.outlet),
    )
    await sql(env.app.db, "UPDATE categories SET station_code = 'LINE'")
    orders = await clone_orders(env.app, placed.order_id, 2, "CONFIRMED")
    settings = Settings.model_validate({**env.settings.model_dump(), "KITCHEN_AUTO_ASSIGN": False})
    tickets = []
    for order_id in orders:
        async with UnitOfWork(env.factory) as uow:
            (kot,) = await create_for_order(uow, settings, order_id)
            tickets.append(kot.id)
            await uow.commit()
    (chef,) = await chefs(env, 1)
    other = await asyncpg.connect(env.app.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = other.transaction()
        await tx.start()
        await other.execute("SELECT id FROM kitchen_stations WHERE code = 'LINE' FOR UPDATE")
        await other.execute("UPDATE kots SET status = 'IN_PROGRESS', started_at = now() WHERE id = $1", tickets[0])

        async def start_second() -> str:
            async with UnitOfWork(env.factory) as uow:
                try:
                    await env.service(uow, chef).start(
                        outlet_id=uuid.UUID(env.k.outlet), kot_id=tickets[1], expected_version=None
                    )
                except StationAtCapacityError:
                    return "full"
                await uow.commit()
                return "started"

        task = asyncio.create_task(start_second())
        await asyncio.sleep(0.5)
        assert not task.done()  # waiting for the other chef's station lock
        await tx.commit()
        assert await asyncio.wait_for(task, 10) == "full"
    finally:
        await other.close()
