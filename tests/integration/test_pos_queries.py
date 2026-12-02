"""
Statement counts of the POS endpoints (7c-1), from the access log's per-request counter (X-DB-Query-Count): FIXED for
1 line and 8 lines of different products / categories, pinned so a regression (an N+1) shows.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.pos_support import pos
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# Warm permission cache; each count includes the session check (1).
#   view   5 = session, bill, lines, outlet + DB clock, the lines' prices (ONE batched statement for every line)
#   add   18 = session, audit before (bill + line count), bill FOR UPDATE, my shift, availability (batched), lines,
#              bill UPDATE (version CAS) + line INSERT, refresh, command_log INSERT + refresh, audit after (bill + line
#              count), audit INSERT, response: lines + outlet + prices
#   send  20 = session, audit before (2), bill FOR UPDATE, my shift, pricing (lines + outlet + prices), order INSERT,
#              order_items INSERT (one multi-row), status-log INSERT, bill UPDATE + refresh, audit after (2), outbox
#              INSERT, audit INSERT, response (3); 8a: + the lines' recipes for the stock hold (ONE statement; none
#              tracked here, so no hold)
EXPECTED = {"view": 5, "add": 18, "send": 21}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_pos_statement_counts_do_not_grow_with_the_bill(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000)
    p = await pos(app)
    c = p.k.cashier
    variants = await _diverse_catalog(app, p.k.shop.root, p.k.outlet, 9)
    await p.shift(c)
    await app.client.get(p.url("/shifts/current"), headers=c.headers)  # warm the permission cache
    seen = {}
    for n in (1, 8):
        bill = await p.bill(c)
        for v in variants[:n]:
            await p.add(bill, c, v, 1)
        row = {
            "view": count(await app.client.get(p.url(f"/bills/{bill['id']}"), headers=c.headers)),
            "add": count(
                await app.client.post(
                    p.url(f"/bills/{bill['id']}/items"), headers=c.headers, json={"variant_id": variants[8], "qty": 1}
                )
            ),
            "send": count(await app.client.post(p.url(f"/bills/{bill['id']}/send"), headers=c.headers, json={})),
        }
        seen[n] = row
    print(f"\npos statements: 1 line {seen[1]}, 8 lines {seen[8]}")  # noqa: T201
    assert seen[1] == seen[8] == EXPECTED, seen
