"""
Dispatch under concurrency (Phase 9a, ADR 0040, SPEC 2.7: rider auto-assignment with SKIP LOCKED). Every test ends
with THE invariant: each rider's active_count equals the deliveries they really hold (ACCEPTED / PICKED_UP), no
rider holds more than max_active, each delivery has at most one pending offer and each rider at most one.
  - capacity: three dispatchers assign three deliveries to one rider (max 2) at once -> exactly 2;
  - two dispatch loops at once never offer one delivery twice nor give one rider two offers;
  - a rider accepting their offer while a dispatcher assigns the same delivery to someone else -> one wins;
  - an accept racing the offer's expiry, a cancel racing an accept: always consistent.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.delivery_support import Fleet, fleet

pytestmark = pytest.mark.db


@pytest.fixture
async def f(make_db_app: DbAppFactory) -> Fleet:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    return await fleet(app)


async def invariant(f: Fleet) -> None:
    rows = await db_rows(
        f.app.db,
        "SELECT r.id, r.active_count, r.max_active,"
        " (SELECT count(*) FROM deliveries d WHERE d.rider_id = r.id AND d.status IN ('ACCEPTED', 'PICKED_UP')) AS held"
        " FROM riders r",
    )
    for r in rows:
        assert r["active_count"] == r["held"] <= r["max_active"], dict(r)
    dup = await db_val(
        f.app.db,
        "SELECT count(*) FROM (SELECT delivery_id FROM delivery_offers WHERE outcome = 'PENDING'"
        " GROUP BY delivery_id HAVING count(*) > 1) x",
    )
    assert dup == 0
    offered = await db_val(f.app.db, "SELECT count(*) FROM deliveries WHERE status = 'OFFERED'")
    pending = await db_val(f.app.db, "SELECT count(*) FROM delivery_offers WHERE outcome = 'PENDING'")
    assert offered == pending


def codes(resps: list[Any]) -> list[str]:
    return sorted("OK" if r.status_code == 200 else r.json()["errors"][0]["code"] for r in resps)


async def test_three_assigns_to_a_rider_with_two_slots_give_exactly_two(f: Fleet) -> None:
    r = await f.rider(100, max_active=2)
    deliveries = [await f.delivery_of((await f.order()).order_id) for _ in range(3)]
    resps = await asyncio.gather(
        *(
            f.app.client.post(
                f.url(f"/deliveries/{d['id']}/assign"), headers=f.dispatcher.headers, json={"rider_id": r.id}
            )
            for d in deliveries
        )
    )
    assert codes(list(resps)) == ["OK", "OK", "RIDER_AT_CAPACITY"]
    assert await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", r.id) == 2
    await invariant(f)


async def test_two_dispatch_loops_never_double_offer(f: Fleet) -> None:
    for n in range(4):
        await f.rider(100 + 50 * n, bearing=90 * n)
    for _ in range(6):
        await f.order()
    runs = await asyncio.gather(f.dispatch(), f.dispatch(), f.dispatch())
    offered = sum(run.offered for run in runs)
    assert offered == 4  # one pending offer per rider at most: 4 riders, 6 deliveries
    assert len({d for run in runs for d in run.offers}) == offered  # never the same delivery twice
    await invariant(f)


async def test_a_rider_accepting_while_a_dispatcher_assigns_someone_else(f: Fleet) -> None:
    for _ in range(5):
        a, b = await f.rider(100), await f.rider(150, bearing=90)
        p = await f.order()
        await f.dispatch()
        offered_to, other = (a, b) if await f.offer_of(a) else (b, a)
        offer = await f.offer_of(offered_to)
        assert offer is not None
        d = await f.delivery_of(p.order_id)
        accept, assign = await asyncio.gather(
            f.act(offered_to, f"/offers/{offer['id']}/accept"),
            f.app.client.post(
                f.url(f"/deliveries/{d['id']}/assign"), headers=f.dispatcher.headers, json={"rider_id": other.id}
            ),
        )
        assert sorted([accept.status_code, assign.status_code])[0] == 200  # at least one wins
        holder = await db_val(f.app.db, "SELECT rider_id::text FROM deliveries WHERE id = $1::uuid", d["id"])
        if accept.status_code == 200:
            assert assign.status_code == 409 and holder == offered_to.id
        else:
            assert accept.json()["errors"][0]["code"] == "OFFER_NOT_PENDING" and holder == other.id
        await invariant(f)
        for r in (a, b):  # off the board for the next round
            await db_val(f.app.db, "UPDATE riders SET on_duty = false WHERE id = $1::uuid", r.id)


async def test_an_accept_racing_the_offers_expiry_is_always_consistent(f: Fleet) -> None:
    for _ in range(6):
        r = await f.rider(100)
        p = await f.order()
        await f.dispatch()
        offer = await f.offer_of(r)
        assert offer is not None
        await db_val(
            f.app.db,
            "UPDATE delivery_offers SET offered_at = now() - interval '1 minute',"
            " expires_at = now() + interval '20 milliseconds' WHERE id = $1::uuid",
            offer["id"],
        )
        await asyncio.sleep(0.02)
        accept, _ = await asyncio.gather(f.act(r, f"/offers/{offer['id']}/accept"), f.dispatch())
        outcome = await db_val(f.app.db, "SELECT outcome FROM delivery_offers WHERE id = $1::uuid", offer["id"])
        status = (await f.delivery_of(p.order_id))["status"]
        if accept.status_code == 200:
            assert outcome == "ACCEPTED" and status == "ACCEPTED"
        else:
            # refused (past its deadline by the DB clock). If the accept held the delivery lock during the sweep,
            # the pass SKIPPED it (SKIP LOCKED): the offer is still PENDING but unacceptable; the NEXT pass expires it
            assert outcome in ("EXPIRED", "PENDING") and status in ("UNASSIGNED", "OFFERED")
            if outcome == "PENDING":
                await f.dispatch()
                assert (
                    await db_val(f.app.db, "SELECT outcome FROM delivery_offers WHERE id = $1::uuid", offer["id"])
                    == "EXPIRED"
                )
        await invariant(f)
        await db_val(f.app.db, "UPDATE riders SET on_duty = false WHERE id = $1::uuid", r.id)


async def test_a_cancel_racing_an_accept_never_leaves_a_slot_taken(f: Fleet) -> None:
    for _ in range(6):
        r = await f.rider(100)
        p = await f.order()
        await f.dispatch()
        offer = await f.offer_of(r)
        assert offer is not None
        accept, cancel = await asyncio.gather(
            f.act(r, f"/offers/{offer['id']}/accept"),
            f.app.client.post(f.url(f"/orders/{p.order_id}/cancel"), headers=f.shop.root, json={"reason": "OTHER"}),
        )
        assert cancel.status_code == 200, cancel.text  # the order is always cancellable before pickup
        status = await db_val(f.app.db, "SELECT status FROM deliveries WHERE order_id = $1::uuid", p.order_id)
        assert status == "CANCELLED"
        assert await db_val(f.app.db, "SELECT active_count FROM riders WHERE id = $1::uuid", r.id) == 0
        assert accept.status_code in (200, 409, 404)
        await invariant(f)
        await db_val(f.app.db, "UPDATE riders SET on_duty = false WHERE id = $1::uuid", r.id)


async def test_the_expiry_sweep_never_expires_a_fresh_offer(f: Fleet) -> None:
    """The sweep picks candidates WITHOUT a lock, so by the time it locks the delivery its overdue offer may have
    been decided and a NEW one made: the re-check under the lock (by the DB clock) must leave the fresh one alone."""
    from app.core.uow import UnitOfWork  # noqa: PLC0415
    from app.modules.delivery.dispatch import _expire  # noqa: PLC0415

    r = await f.rider(100)
    p = await f.order()
    await f.dispatch()
    offer = await f.offer_of(r)
    assert offer is not None
    d = await f.delivery_of(p.order_id)
    async with UnitOfWork(f.app.container.session_factory) as uow:
        assert await _expire(uow, uuid.UUID(d["id"])) is False
        await uow.commit()
    assert await db_val(f.app.db, "SELECT outcome FROM delivery_offers WHERE id = $1::uuid", offer["id"]) == "PENDING"
    await invariant(f)
