"""
Stock count concurrency (Phase 8c-1) on Postgres, each request its own pooled connection:
  - posting racing 15 checkouts on the same ingredient: nothing held is ever counted away, nothing goes negative, no
    deadlock, the books agree (the stock row lock: free stock read under it, after the count row lock);
  - the same count posted four times at once: applied ONCE (the count row lock), the others 409;
  - six counts opened at once at one outlet: one opens, five 409 COUNT_ALREADY_OPEN (the partial UNIQUE index);
  - counters recounting while the count is submitted: a recount either lands BEFORE the submit (the submitter waits
    for the counters' FOR SHARE) or is refused 409; the reviewer sees exactly what the last successful counter wrote.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from typing import Any

import httpx
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.inventory_support import adjust, books, item, outlet_inv, recipe
from tests.integration.kitchen_support import staff
from tests.integration.purchasing_support import soon
from tests.integration.stock_counts_support import counting, lines_of
from tests.integration.test_checkout_saga import Env, buyers, outcome
from tests.integration.test_checkout_saga import env as env  # noqa: PLC0414 - re-exported fixture

pytestmark = pytest.mark.db
DEADLOCKS = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"


@pytest.fixture
async def mapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


def _code(r: httpx.Response) -> str:
    return str(r.status_code) if r.status_code < 300 else f"{r.status_code} {r.json()['errors'][0]['code']}"


async def _api(app: DbApp, verb: str, url: str, headers: dict[str, str], **body: Any) -> Any:
    resp = await app.client.request(verb, url, headers=headers, json=body)
    assert resp.status_code < 300, resp.text
    return resp.json()["data"]


async def test_a_post_racing_checkouts_never_counts_away_what_is_held(env: Env) -> None:
    s, root = env.shop, env.shop.root
    chicken = await item(env.app, root, "CHICKEN")
    await recipe(env.app, root, s.biryani_small, (chicken, 100))
    await adjust(env.app, root, s.outlet, chicken, 1000)  # 10 portions, no cost known: the count needs four eyes
    counter = await staff(env.app, "INVENTORY_MANAGER", s.outlet)
    url = f"{outlet_inv(s.outlet)}/counts"
    c = await _api(env.app, "POST", url, counter.headers, item_ids=[chicken])
    await _api(
        env.app, "PUT", f"{url}/{c['id']}/lines", counter.headers, lines=[{"item_id": chicken, "counted_qty": 600}]
    )
    c = await _api(env.app, "POST", f"{url}/{c['id']}/submit", counter.headers, version=c["version"])
    people = await buyers(env, 15)
    fac = env.facade()
    before = await db_val(env.app.db, DEADLOCKS)
    results: list[Any] = await asyncio.gather(
        env.app.client.post(f"{url}/{c['id']}/post", headers=root, json={"version": c["version"]}),
        *(outcome(fac, cid, f"key-count-{i:06d}", h, retry_503=5) for i, (cid, h) in enumerate(people)),
    )
    posted = _code(results[0])
    placed = Counter(results[1:])
    assert posted in {"200", "409 STOCK_BELOW_RESERVED"}, results[0].text
    assert set(placed) <= {"201", "OUT_OF_STOCK"}, placed
    orders = placed["201"]
    if posted == "200":  # the 400 g the count found missing left first: at most 6 portions could be held
        assert orders <= 6, placed
        assert await books(env.app, s.outlet, chicken) == {"on_hand": 600, "reserved": 100 * orders}
    else:  # the orders held more than 600 first: the count was refused, nothing applied
        assert orders > 6, placed
        assert await books(env.app, s.outlet, chicken) == {"on_hand": 1000, "reserved": 100 * orders}
    await db_val(env.app.db, "SELECT pg_stat_clear_snapshot()")
    assert await db_val(env.app.db, DEADLOCKS) == before


async def test_the_same_count_posted_four_times_at_once_applies_once(mapp: DbApp) -> None:
    k = await counting(mapp)
    b = k.m.b
    await k.m.grn(b.chicken, 10000, 250000, soon(5))
    c = await k.open(b.chicken)
    c = await k.record(c, (b.chicken, 9000))
    c = await k.step(c, "submit")
    results = await asyncio.gather(
        *(
            mapp.client.post(k.url(f"/{c['id']}/post"), headers=k.second.headers, json={"version": c["version"]})
            for _ in range(4)
        )
    )
    codes = Counter(_code(r) for r in results)
    assert codes["200"] == 1 and set(codes) <= {"200", "409 STALE_VERSION", "409 INVALID_STATE_TRANSITION"}, codes
    assert await books(mapp, k.a, b.chicken) == {"on_hand": 9000, "reserved": 0}
    moves = await db_val(mapp.db, "SELECT count(*) FROM stock_ledger WHERE kind = 'COUNT_OUT'")
    assert moves == 1
    assert await db_val(mapp.db, "SELECT count(*) FROM audit_logs WHERE action = 'inventory.count.post'") == 1


async def test_six_counts_opened_at_once_one_opens(mapp: DbApp) -> None:
    k = await counting(mapp)
    await k.m.grn(k.m.b.chicken, 1000, 25000, soon(5))
    results = await asyncio.gather(
        *(mapp.client.post(k.url(), headers=k.buyer.headers, json={"item_ids": [k.m.b.chicken]}) for _ in range(6))
    )
    assert Counter(_code(r) for r in results) == {"201": 1, "409 COUNT_ALREADY_OPEN": 5}
    assert await db_val(mapp.db, "SELECT count(*) FROM stock_counts") == 1


async def test_recounts_racing_the_submit_land_before_it_or_are_refused(mapp: DbApp) -> None:
    k = await counting(mapp)
    b = k.m.b
    await k.m.grn(b.chicken, 10000, 250000, soon(5))
    await k.m.grn(b.rice, 10000, 60000)
    for _ in range(5):
        c = await k.open(b.chicken, b.rice)
        c = await k.record(c, (b.chicken, 1), (b.rice, 1))
        values = [100 * (n + 1) for n in range(8)]
        recounts = [
            mapp.client.put(
                k.url(f"/{c['id']}/lines"),
                headers=(k.buyer if n % 2 else k.second).headers,
                json={"lines": [{"item_id": b.chicken, "counted_qty": v}]},
            )
            for n, v in enumerate(values)
        ]
        submit = mapp.client.post(k.url(f"/{c['id']}/submit"), headers=k.buyer.headers, json={"version": c["version"]})
        results = await asyncio.gather(submit, *recounts)
        assert results[0].status_code == 200, results[0].text
        landed = {v for v, r in zip(values, results[1:], strict=True) if r.status_code == 200}
        refused = {v for v, r in zip(values, results[1:], strict=True) if r.status_code != 200}
        assert all(_code(r) == "409 INVALID_STATE_TRANSITION" for r in results[1:] if r.status_code != 200)
        after = await db_val(
            mapp.db,
            "SELECT count(*) FROM stock_count_lines l JOIN stock_counts c ON c.id = l.count_id"
            " WHERE c.id = $1 AND l.counted_at > c.submitted_at",
            uuid.UUID(c["id"]),
        )
        assert after == 0  # no line changed once the count was submitted (the submitter waited for the counters)
        final = lines_of(await k.get(c))[b.chicken]["counted_qty"]
        assert final not in refused and (final in landed or (final == 1 and not landed)), (final, landed)
        await k.step(await k.get(c), "cancel", reason="race test round")
