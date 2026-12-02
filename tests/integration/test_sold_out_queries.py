"""
Statement counts of the sold-out-from-stock paths (Phase 8c-3a), from X-DB-Query-Count, BEFORE and AFTER pinned:
  - the outlet's product list: a cache miss and a cache hit, with 5 and with 200 tracked variants on the page (the
    stock overlay is ONE set-based statement for the whole page, applied after the cache);
  - one product's detail (hit); add-to-cart; GET /cart (the priced cart: stock folded into its line statement);
  - a tracked COD checkout (+1 over 8a-8c-2: the shortage is read AFTER the stock row locks).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, item
from tests.integration.checkout_support import buyer, checkout, ready_shop
from tests.integration.coupon_support import CUSTOMER
from tests.integration.inventory_support import adjust, recipe
from tests.integration.inventory_support import item as ingredient
from tests.integration.order_change_support import key
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# 8c-2 (measured before 8c-3a): list miss 3 / hit 0, detail hit 0, add 9, GET /cart 3, tracked checkout 40.
BEFORE = {"list_miss": 3, "list_hit": 0, "detail_hit": 0, "add": 9, "cart": 3, "checkout": 40}
# 8c-3a: + the stock overlay on every list / detail read (ONE statement, any page size; never cached); add-to-cart and
# GET /cart unchanged (the rule is folded into their existing statement); checkout + 1 (free read AFTER the locks).
AFTER: dict[str, int] | None = {"list_miss": 4, "list_hit": 1, "detail_hit": 1, "add": 9, "cart": 3, "checkout": 41}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def measure(app: DbApp, s: Any, variants: list[str], tag: str) -> dict[str, int]:
    url = f"{CUSTOMER}/outlets/{s.outlet}/products"
    limit = min(len(variants), 50)
    misses = [count(await app.client.get(url, params={"limit": limit, "sort": "newest"}))]
    hits = [count(await app.client.get(url, params={"limit": limit, "sort": "newest"}))]
    cursor = (await app.client.get(url, params={"limit": limit, "sort": "newest"})).json()["meta"]["next_cursor"]
    while cursor is not None and len(misses) < 4:  # every page of a 200-variant menu costs the same, miss and hit
        page = {"limit": limit, "sort": "newest", "cursor": cursor}
        resp = await app.client.get(url, params=page)
        misses.append(count(resp))
        hits.append(count(await app.client.get(url, params=page)))
        cursor = resp.json()["meta"]["next_cursor"]
    assert len(set(misses)) == 1 and len(set(hits)) == 1, (misses, hits)
    first = (await app.client.get(url, params={"limit": 1})).json()["data"]["items"][0]["id"]
    await app.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products/{first}")
    detail = count(await app.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products/{first}"))
    b = await buyer(app, s, f"+91991{len(variants):07d}", (variants[0], 1))
    add = count(await app.client.post(f"{CART}/items", headers=b.headers, json=item(s.outlet, variants[1], 1)))
    cart = count(await app.client.get(CART, headers=b.headers))
    placed = count(await checkout(app, b, key(f"sold-{tag}")))
    return {
        "list_miss": misses[0],
        "list_hit": hits[0],
        "detail_hit": detail,
        "add": add,
        "cart": cart,
        "checkout": placed,
    }


async def test_sold_out_paths_cost_the_same_for_5_and_200_variants(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(
        EXPOSE_DB_HEADERS=True,
        RATE_LIMIT_AUTH=1000,
        RATE_LIMIT_ADMIN=100_000,
        RATE_LIMIT_DEFAULT=100_000,
        RATE_LIMIT_USER=100_000,
    )
    s = await ready_shop(app)
    root = s.root
    rice, salt = await ingredient(app, root, "RICE", rule="FIFO"), await ingredient(app, root, "SALT")
    await adjust(app, root, s.outlet, rice, 10_000_000)
    await adjust(app, root, s.outlet, salt, 10_000_000)
    variants = await _diverse_catalog(app, root, s.outlet, 5)
    for v in variants:
        await recipe(app, root, v, (rice, 100), (salt, 5))
    small = await measure(app, s, variants, "5")
    more = await _diverse_catalog(app, root, s.outlet, 195, start=5)
    for v in more:
        await recipe(app, root, v, (rice, 100), (salt, 5))
    large = await measure(app, s, more[::-1] + variants, "200")
    print(f"\nsold-out statements: 5 variants {small}, 200 variants {large}")  # noqa: T201
    assert small == large, (small, large)
    assert small == (AFTER or BEFORE), small
