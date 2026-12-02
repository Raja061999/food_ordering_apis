"""
Statement counts of the 8c-2 reads and writes (X-DB-Query-Count, the access log's per-request counter):
  - the outlet valuation: the SAME count for 1 item and for 500 items (page + totals: two statements whatever the
    size), and the head-office summary for 1 or 2 outlets;
  - setting the reorder / par level, and the reorder suggestions (one statement for the list).
The 500 items are inserted in bulk SQL (books consistent: one batch each, on_hand = the batch).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.cart_support import db_val
from tests.integration.inventory_support import INV, outlet_inv
from tests.integration.stock_moves_support import moves

pytestmark = pytest.mark.db

# valuation: session, the page, the totals (+ the outlet 404 check); summary: session + one statement
VALUATION = 4
SUMMARY = 2
LEVELS = 9  # PUT reorder-level with a par level (session, outlet, row, update in a savepoint, audit, refresh, ...)
SUGGESTIONS = 2


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


BULK = """
WITH items AS (
    INSERT INTO inventory_items (id, code, name, unit, deduction_rule)
    SELECT gen_random_uuid(), 'BULK-' || lpad(g::text, 4, '0'), 'Bulk item ' || g, 'g', 'FIFO'
    FROM generate_series(1, $2) g
    RETURNING id
), stock AS (
    INSERT INTO inventory_stock (id, outlet_id, item_id, on_hand, reserved, reorder_level)
    SELECT gen_random_uuid(), $1, id, 1000, 0, 0 FROM items
    RETURNING item_id
)
INSERT INTO inventory_batches (id, outlet_id, item_id, source, qty_received, qty_remaining, cost_paise, expires_on)
SELECT gen_random_uuid(), $1, item_id, 'GRN', 1000, 1000, 3333, current_date + 30 FROM stock
"""


async def test_valuation_is_fixed_whatever_the_size(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    m = await moves(app)
    root = m.b.root
    await db_val(app.db, BULK, uuid.UUID(m.other), 1)  # outlet B: one item
    warm = await app.client.get(f"{outlet_inv(m.other)}/valuation", headers=root)  # caches (permissions)
    count(warm)
    one = count(await app.client.get(f"{outlet_inv(m.other)}/valuation", headers=root))
    summary_one = count(await app.client.get(f"{INV}/valuation", headers=root))
    await db_val(app.db, BULK.replace("'BULK-'", "'MANY-'"), uuid.UUID(m.a), 500)  # outlet A: 500 items
    resp = await app.client.get(f"{outlet_inv(m.a)}/valuation", headers=root, params={"limit": 500})
    many = count(resp)
    assert len(resp.json()["data"]["items"]) == 500
    assert resp.json()["data"]["totals"]["usable_value_paise"] == 500 * 3333
    summary_two = count(await app.client.get(f"{INV}/valuation", headers=root))
    print(f"\nvaluation statements: 1 item {one}, 500 items {many}; summary {summary_one}/{summary_two}")  # noqa: T201
    assert one == many == VALUATION
    assert summary_one == summary_two == SUMMARY

    url = f"{outlet_inv(m.a)}/stock/{m.b.rice}/reorder-level"
    await app.client.put(url, headers=root, json={"reorder_level": 100})
    levels = count(await app.client.put(url, headers=root, json={"reorder_level": 5000, "par_level": 9000}))
    suggestions = count(await app.client.get(f"{outlet_inv(m.a)}/reorder-suggestions", headers=root))
    print(f"levels {levels}, suggestions {suggestions}")  # noqa: T201
    assert (levels, suggestions) == (LEVELS, SUGGESTIONS)
