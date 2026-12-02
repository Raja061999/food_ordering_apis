"""
Statement counts of purchasing (Phase 8b-1), from the access log's per-request counter (X-DB-Query-Count):
  - a goods receipt grows by a FIXED number of statements per extra line (pinned), never by a lookup per line:
    batches, ledger rows and receipt lines are multi-row INSERTs; the supplier's prices are ONE upsert; what grows is
    the per-row UPDATEs with their version CAS (the stock row, the order line);
  - a replayed receipt (same Idempotency-Key) is a few reads and writes nothing;
  - the reads are fixed whatever the number of rows: an order with its lines, the list, the reorder suggestions (ONE
    statement for the suggestions themselves).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.inventory_support import call, item, outlet_inv
from tests.integration.purchasing_support import buying, key, line, pos, soon, supplies

pytestmark = pytest.mark.db

# A one-line receipt: the session; the key pre-check; the audit's "before" snapshot (order + lines); the order FOR
# UPDATE; the key re-check under it; the order's lines; the items' rules; the outlet's timezone; the stock rows
# (create-if-missing + FOR UPDATE); the receipt; batches + ledger rows + order-line UPDATE; the receipt lines; the
# supplier price upsert; the order UPDATE; StockLow watch; the outbox row; the "after" snapshot; the audit row.
# + 2 (8c-3b menu crossings: the free quantities right after the stock locks, the crossing check after the writes)
EXPECTED_ONE_LINE = 25
# each extra DISTINCT item: its stock row's UPDATE (per row: version CAS). Batches, ledger rows, order-line updates and
# receipt lines are batched (multi-row INSERT / executemany); prices are ONE upsert.
PER_EXTRA_LINE = 1
# the same Idempotency-Key again: the session, the key lookup, the receipt's lines. Nothing written.
EXPECTED_REPLAY = 3
# order: session, order + supplier, lines + items. list: session, the page. suggestions: session, ONE statement.
READS = {"order": 3, "list": 2, "suggestions": 2}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_a_receipt_grows_per_line_by_a_fixed_amount(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    b = await buying(app)
    items = [await item(app, b.root, f"Q-ING-{n}", rule="FIFO") for n in range(4)]
    seen: dict[str, int] = {}
    for n in (1, 2, 4):
        po = await b.approved(*[(i, 2, 1000, 5000) for i in items[:n]])
        idem = key()
        lines = [line(po, i, 1, expires_on=soon().isoformat()) for i in items[:n]]
        seen[f"{n} lines"] = count(await b.receive(po, *lines, idem=idem))
        if n == 1:
            seen["replay"] = count(await b.receive(po, *lines, idem=idem))
    print(f"\nreceipt statements: {seen}")  # noqa: T201
    assert seen["1 lines"] == EXPECTED_ONE_LINE, seen
    assert seen["2 lines"] == EXPECTED_ONE_LINE + PER_EXTRA_LINE, seen
    assert seen["4 lines"] == EXPECTED_ONE_LINE + 3 * PER_EXTRA_LINE, seen
    assert seen["replay"] == EXPECTED_REPLAY, seen


async def test_purchasing_reads_are_fixed(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    b = await buying(app)
    seen: dict[int, dict[str, int]] = {}
    for n in (1, 8):
        items = [await item(app, b.root, f"R{n}-{i}", rule="FIFO") for i in range(n)]
        for i in items:
            await call(app, "PUT", f"{outlet_inv(b.outlet)}/stock/{i}/reorder-level", b.root, reorder_level=1000)
            await supplies(app, b.root, b.supplier, i, 500, price=1000, preferred=True)
        po = await b.approved(*[(i, 1, 500, 1000) for i in items])
        for _ in range(n):
            await b.draft((items[0], 1, 500, 1000))
        seen[n] = {
            "order": count(await app.client.get(pos(b.outlet, f"/{po['id']}"), headers=b.buyer.headers)),
            "list": count(await app.client.get(pos(b.outlet), headers=b.buyer.headers)),
            "suggestions": count(
                await app.client.get(f"{outlet_inv(b.outlet)}/reorder-suggestions", headers=b.buyer.headers)
            ),
        }
    print(f"\npurchasing read statements: {seen}")  # noqa: T201
    assert seen[1] == seen[8] == READS, seen
