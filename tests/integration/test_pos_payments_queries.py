"""
Statement counts of the 7c-2 endpoints, from the access log's per-request counter (X-DB-Query-Count): FIXED for a
1-line and an 8-line bill (a settling payment builds the invoice from ONE order_items read) and for a shift with 1 or
8 paid bills (the report is 4 aggregate statements), pinned so a regression (an N+1) shows.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.pos_support import key, pos
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# Warm permission cache; each count includes the session check (1).
#   view    5 = session, bill, order, payments, invoice
#   part   18 = session, audit before (bill + lines), replay probe, bill FOR UPDATE, replay probe again, shift FOR
#               SHARE, order FOR UPDATE, payments, savepoint + INSERT + release, settle check (payments), audit after
#               (2), audit INSERT, response (bill, order, payments, invoice)
#   settle 28 = part + the PAID move (bill + order UPDATE), invoice: existing?, outlet, order_items (ONE read for any
#               number of lines), DB clock, advisory lock, max(seq), INSERT, bill refresh
#   report  6 = session, shift, DB clock, the 3 aggregates (bills + orders + invoices, tenders, cash movements)
#   close  13 = session, audit before, shift FOR UPDATE, the 3 aggregates, DB clock, UPDATE + refresh, audit after +
#               INSERT, response drawer (cash sales, movements)
EXPECTED = {"view": 5, "part": 18, "settle": 28, "report": 6, "close": 13}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_payment_and_report_statement_counts_do_not_grow(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000)
    p = await pos(app)
    c = p.k.cashier
    variants = await _diverse_catalog(app, p.k.shop.root, p.k.outlet, 8)
    seen: dict[int, dict[str, int]] = {}
    for n in (1, 8):
        shift = await p.shift(c)
        await app.client.get(p.url("/shifts/current"), headers=c.headers)  # warm the permission cache
        bills = []
        for _ in range(n):
            bill = await p.bill(c)
            for v in variants[:n]:
                await p.add(bill, c, v, 1)
            bills.append(await p.call("POST", f"/bills/{bill['id']}/send", c))
        url = p.url(f"/bills/{bills[0]['id']}/payments")
        row = {
            "view": count(await app.client.get(url, headers=c.headers)),
            "part": count(
                await app.client.post(
                    url,
                    headers=c.headers,
                    json={"method": "CARD", "client_key": key(), "amount_paise": 100, "reference": "APR-1"},
                )
            ),
            "settle": count(
                await app.client.post(url, headers=c.headers, json={"method": "CASH", "client_key": key()})
            ),
        }
        for bill in bills[1:]:
            await p.pay(bill, c, "CASH")
        row["report"] = count(await app.client.get(p.url(f"/shifts/{shift['id']}/report"), headers=c.headers))
        row["close"] = count(
            await app.client.post(
                p.url(f"/shifts/{shift['id']}/close"),
                headers=c.headers,
                json={"counted_cash_paise": 0, "variance_reason": "statement-count test"},
            )
        )
        seen[n] = row
    print(f"\npayment statements: 1 line / 1 bill {seen[1]}, 8 lines / 8 bills {seen[8]}")  # noqa: T201
    assert seen[1] == seen[8] == EXPECTED, seen
