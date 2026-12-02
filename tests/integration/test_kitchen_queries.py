"""
Statement counts of the 7a endpoints and of KOT creation, pinned so a regression (an N+1) shows:
FIXED for 1 line and 8 lines of different products / categories, for a queue of 1 and of 6 orders / tickets.
HTTP endpoints are read from the access log's per-request counter (X-DB-Query-Count); KOT creation (the consumer's
transaction) from an engine event.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.core.uow import UnitOfWork
from app.modules.kitchen.live import KitchenFeed
from app.modules.kitchen.tickets import create_for_order
from app.modules.rbac.effective import EffectivePermissions
from tests.conftest import FAKE_SUPER_ADMIN, DbAppFactory, make_settings
from tests.integration.kitchen_support import accepted_with_kots, kitchen
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# Warm caches (the caller's permission set cached in Redis). Each includes the session check (1).
#   accept      13 = session, audit before, lock_timeout, order FOR UPDATE + clock, status CAS UPDATE, refresh,
#                    status-log INSERT, lines (OrderConfirmed), audit after, outbox INSERT, audit INSERT,
#                    response: lines + timeline
#   reject      14 = the same shape: lines (stock release) instead of after-accept lines; refund due in the CAS;
#                    8a: + the order's stock hold by key (none here: nothing tracked)
#   start       18 = session, audit before, ticket's order id, lock_timeout, order FOR UPDATE, ticket FOR UPDATE,
#                    my profile, station FOR UPDATE (7b capacity; + the IN_PROGRESS count only when it has one),
#                    ticket CAS UPDATE, refresh, ticket counts, order CAS UPDATE, refresh, status-log INSERT, audit
#                    after, outbox INSERT (both events), audit INSERT, response lines
#   done        17 = start's shape (no profile probe for one's own ticket; + the order's READY move)
#   queue / kots 2 = session + ONE query (kots: + ONE query for every ticket's lines: no N+1)
#   create_kots 14 = lock_timeout, order FOR UPDATE, existing stations, lines, routing (products + categories),
#                    active stations, business date, advisory lock, max(kot_no), chef pick, kot INSERT, kot_items
#                    INSERT (one multi-row), refresh, outbox INSERT  (per extra station: + the 6 from the lock on)
EXPECTED = {"accept": 13, "create_kots": 14, "start": 18, "done": 17, "queue": 2, "kots": 2, "reject": 14}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_outlet_order_and_kitchen_statement_counts_are_fixed(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000)
    k = await kitchen(app, chefs=[()])
    variants = await _diverse_catalog(app, k.shop.root, k.outlet, 8)
    engine = create_async_engine(app.db.app_url)
    statements: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    settings = make_settings(DATABASE_URL=app.db.app_url)
    seen: dict[int, dict[str, int]] = {}
    for who in (k.manager, k.chefs[0]):  # warm each caller's permission cache (a miss costs one query)
        assert (await app.client.get(k.kitchen("/kots"), headers=who.headers)).status_code == 200
    try:
        for n in (1, 8):
            placed = await k.place(*((v, 1) for v in variants[:n]))
            row: dict[str, int] = {}
            row["accept"] = count(
                await app.client.post(k.orders(f"/{placed.order_id}/accept"), headers=k.manager.headers, json={})
            )
            statements.clear()
            async with UnitOfWork(build_session_factory(engine)) as uow:
                made = await create_for_order(uow, settings, uuid.UUID(placed.order_id))
                await uow.commit()
            assert len(made) == 1  # every line routes to MAIN here: one ticket, whatever the line count
            row["create_kots"] = len(statements)
            (kot,) = made
            chef = k.chefs[0]
            url = k.kitchen(f"/kots/{kot.id}")
            row["start"] = count(await app.client.post(f"{url}/start", headers=chef.headers, json={}))
            row["done"] = count(await app.client.post(f"{url}/done", headers=chef.headers, json={}))
            row["queue"] = count(await app.client.get(k.orders(), headers=k.manager.headers))
            row["kots"] = count(await app.client.get(k.kitchen("/kots"), headers=k.manager.headers))
            other = await k.place(*((v, 1) for v in variants[:n]))
            row["reject"] = count(
                await app.client.post(
                    k.orders(f"/{other.order_id}/reject"), headers=k.manager.headers, json={"reason": "OTHER"}
                )
            )
            seen[n] = row
    finally:
        await engine.dispose()
    print(f"\n7a statements: 1 line {seen[1]}, 8 lines {seen[8]}")  # noqa: T201
    assert seen[1] == seen[8] == EXPECTED, seen


async def test_the_kds_snapshot_costs_the_same_for_one_ticket_and_many(make_db_app: DbAppFactory) -> None:
    """7b: queue + every ticket's lines (ONE query) + the station load (stations + ONE grouped count) = 4."""
    app = await make_db_app(RATE_LIMIT_AUTH=1000)
    k = await kitchen(app, chefs=[()])
    feed = KitchenFeed(app.container, {"outlet_id": k.outlet})
    feed.principal = FAKE_SUPER_ADMIN
    feed.permissions = EffectivePermissions(str(FAKE_SUPER_ADMIN.subject_id), is_super_admin=True)
    statements: list[str] = []
    event.listen(app.container.engine.sync_engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    seen = {}
    for n in (1, 6):
        while len((await feed.snapshot(k.outlet)).data["kots"]) < n:
            await accepted_with_kots(k, (k.shop.cola, 1))
        statements.clear()
        snap = await feed.snapshot(k.outlet)
        seen[n] = (len(snap.data["kots"]), len(statements))
    assert seen == {1: (1, 4), 6: (6, 4)}, seen
