"""
Statement counts with TRACKED ingredients (Phase 8a), from the access log's per-request counter (X-DB-Query-Count):
  - a COD checkout whose lines use the same two ingredients costs the same for 1 line and 8 lines (recipes: ONE
    statement; the hold's lines and ledger rows: multi-row INSERTs);
  - each extra DISTINCT ingredient adds exactly one statement (its stock row's UPDATE: per row, with its version CAS),
    never one per line: pinned, so an N+1 shows;
  - the admin reads are fixed whatever the number of rows: stock list 3 (session, outlet, the join), one item with its
    batches 4 (session, item, stock row, batches), ledger 2 (session, the page).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.checkout_support import buyer, checkout, ready_shop
from tests.integration.inventory_support import adjust, item, outlet_inv, recipe
from tests.integration.order_change_support import key
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# Warm caches. A COD checkout with tracked lines = the untracked 32 (test_checkout_queries; its recipe lookup included)
#   + 7: hold by key, stock rows FOR UPDATE (ONE statement for all), hold by key again (under the locks), the free
#        quantities (8c-3a: stock_shortage, its own statement AFTER the locks), hold INSERT, hold lines INSERT
#        (multi-row), ledger INSERT (multi-row)
#   + 1 per DISTINCT ingredient: its stock row's UPDATE (version CAS, per row)
EXPECTED_TWO_INGREDIENTS = 41
PER_EXTRA_INGREDIENT = 1


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_tracked_checkout_grows_per_ingredient_never_per_line(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000)
    s = await ready_shop(app)
    root = s.root
    variants = await _diverse_catalog(app, root, s.outlet, 8)
    items = [await item(app, root, f"ING-{n}") for n in range(6)]
    for i in items:
        await adjust(app, root, s.outlet, i, 1_000_000)
    for v in variants:
        await recipe(app, root, v, (items[0], 10), (items[1], 20))  # every dish: the same two ingredients
    seen: dict[str, int] = {}
    for label, lines in (("1 line", variants[:1]), ("8 lines", variants)):
        b = await buyer(app, s, f"+91990000{len(seen):04d}", *[(v, 1) for v in lines])
        seen[label] = count(await checkout(app, b, key("q")))
    # one dish with 6 distinct ingredients: + 4 over the two-ingredient checkout
    await recipe(app, root, variants[0], *[(i, 5) for i in items])
    b = await buyer(app, s, "+919900009999", (variants[0], 1))
    seen["6 ingredients"] = count(await checkout(app, b, key("q6")))
    print(f"\ntracked checkout statements: {seen}")  # noqa: T201
    assert seen["1 line"] == seen["8 lines"] == EXPECTED_TWO_INGREDIENTS, seen
    assert seen["6 ingredients"] == EXPECTED_TWO_INGREDIENTS + 4 * PER_EXTRA_INGREDIENT, seen


async def test_inventory_reads_are_fixed(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000)
    s = await ready_shop(app)
    root = s.root
    seen: dict[int, dict[str, int]] = {}
    for n in (1, 8):
        items = [await item(app, root, f"R{n}-{i}") for i in range(n)]
        for i in items:
            for _ in range(n):
                await adjust(app, root, s.outlet, i, 100)
        base = outlet_inv(s.outlet)
        seen[n] = {
            "list": count(await app.client.get(f"{base}/stock", headers=root)),
            "item": count(await app.client.get(f"{base}/stock/{items[0]}", headers=root)),
            "ledger": count(await app.client.get(f"{base}/stock/{items[0]}/ledger", headers=root)),
        }
    print(f"\ninventory read statements: {seen}")  # noqa: T201
    assert seen[1] == seen[8] == {"list": 3, "item": 4, "ledger": 2}, seen
