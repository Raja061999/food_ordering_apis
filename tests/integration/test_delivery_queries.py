"""
Statement counts of the delivery routes (Phase 9a), from X-DB-Query-Count, pinned: each is a FIXED number,
independent of how many riders / deliveries exist (measured with 1 and 6 riders on the board).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.delivery_support import RIDER, Fleet, fleet
from tests.integration.order_change_support import Placed

pytestmark = pytest.mark.db

# Every count includes the request's session / permission check. Measured, then pinned (the same with 1 and 6 riders):
#   position 5: rider profile, the device-clock check, the history insert (9b-1), the newest-wins upsert;
#   offers 3: profile, my pending offer (uq_delivery_offers_rider_pending);
#   accept 13: profile; offer -> delivery id; LOCK delivery; LOCK offer; the DB-clock expiry check; LOCK rider; the
#              rider / offer UPDATEs; the delivery compare-and-set + refresh; the outbox row;
#              9c-1 +1 for a COD delivery (these are COD): the in-flight COD sum under the rider lock (0 when prepaid);
#   pickup 12: profile; delivery -> order id; LOCK order (+ lock_timeout); LOCK delivery; delivery CAS + refresh;
#              order CAS + refresh + status-log row; two outbox rows;
#   deliver 15: as pickup + LOCK rider and its UPDATE (the slot back, and 9c-1 the cash in hand: the SAME UPDATE)
#               + 9c-1 the COLLECTION ledger INSERT (COD; the order's capture rides its status UPDATE: +0);
#   customer_order 4: order + items + timeline (5b) + the delivery view (1, this phase);
#   board 2 / riders 2: one statement each.
PINNED = {
    "position": 5,
    "offers": 3,
    "accept": 13,  # 9a: 12; 9c-1 +1 (COD: the in-flight sum)
    "pickup": 12,
    "deliver": 15,  # 9a: 14; 9c-1 +1 (COD: the collection row)
    "board": 2,
    "riders": 2,
    "customer_order": 4,
}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def _measure(f: Fleet, placed: dict[str, Placed]) -> dict[str, int]:
    r = f.riders[0]
    new = await f.order()
    placed[new.order_id] = new
    await f.dispatch()
    seen: dict[str, int] = {}
    seen["position"] = count(await f.move(r, 90))
    offers = await f.app.client.get(f"{RIDER}/offers", headers=r.headers)
    seen["offers"] = count(offers)
    offer = offers.json()["data"][0]
    accepted = await f.act(r, f"/offers/{offer['id']}/accept")
    seen["accept"] = count(accepted)
    d = accepted.json()["data"]
    p = placed[d["order_id"]]  # the oldest queued delivery went to the nearest rider: follow that order
    await f.status(p.order_id, "READY")
    seen["pickup"] = count(await f.act(r, f"/deliveries/{d['id']}/pickup"))
    code = await f.customer_code(p)
    seen["customer_order"] = count(
        await f.app.client.get(f"/api/v1/customer/orders/{p.order_id}", headers=p.buyer.headers)
    )
    seen["deliver"] = count(await f.act(r, f"/deliveries/{d['id']}/deliver", code=code))
    seen["board"] = count(await f.app.client.get(f.url("/deliveries"), headers=f.dispatcher.headers))
    seen["riders"] = count(await f.app.client.get(f.url("/riders"), headers=f.dispatcher.headers))
    return seen


async def test_delivery_routes_cost_a_fixed_number_of_statements(make_db_app: DbAppFactory) -> None:
    app: DbApp = await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )
    f = await fleet(app)
    placed: dict[str, Placed] = {}
    await f.rider(100, max_active=5)
    small = await _measure(f, placed)
    for n in range(5):
        await f.rider(2000 + n * 100, bearing=60 * n)
    for _ in range(3):
        extra = await f.order()
        placed[extra.order_id] = extra
    big = await _measure(f, placed)
    assert small == big, (small, big)
    assert small == PINNED, small
