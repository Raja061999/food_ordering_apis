"""
Statement counts of stock counts (Phase 8c-1), from the access log's per-request counter (X-DB-Query-Count):
  - open / record / submit / post / cancel pinned for 1 and 3 ingredients: line inserts and the counted-line updates
    are batched; what grows on POST is the per-row version-CAS UPDATEs (stock rows, batches taken) and a found
    item's new batch: an N+1 shows;
  - the reads (one count, the list) are fixed whatever the size.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.inventory_support import item
from tests.integration.stock_counts_support import counting

pytestmark = pytest.mark.db

# Pinned (each ingredient has ONE costed batch; lines alternate: lose 100, find 100, lose 100):
#   open 12 (lines: one multi-row INSERT); record 8 (ONE UPDATE ... FROM (VALUES) with the system quantity folded in,
#   whatever the number of lines); submit 10; cancel 9;
#   post 19 for one losing line; 25 for lose + find + lose: a losing item adds its batches SELECT and the UPDATEs of
#   its batch and stock row (version CAS, per row); a found one its stock row UPDATE and, once, the shelf-cost read;
#   the lines' results are ONE UPDATE ... FROM (VALUES). 8c-3b: post + 2 (menu crossings: the free quantities right
#   after the stock locks, the crossing check after the writes; ONE statement each whatever the number of items).
COUNTS = {
    "1": {"open": 12, "record": 8, "submit": 10, "post": 21, "cancel": 9},
    "3": {"open": 12, "record": 8, "submit": 10, "post": 27, "cancel": 9},
}
# one count: session, the count, its lines + items; the list: session, the page
READS = {"count": 3, "counts": 2}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_count_steps_grow_per_item_and_reads_are_fixed(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    k = await counting(app)
    items = [await item(app, k.m.b.root, f"QC-{n}", rule="FIFO") for n in range(4)]
    for i in items:
        await k.m.grn(i, 1000, 3000)
    warm = await k.open(items[0])  # warm caches (permissions) before measuring
    await k.step(warm, "cancel", reason="warm up")
    seen: dict[str, dict[str, int]] = {}
    reads: dict[str, dict[str, int]] = {}
    for n, mine in ((1, items[:1]), (3, items[1:])):
        h = k.buyer.headers
        opened = await app.client.post(k.url(), headers=h, json={"item_ids": mine})
        c = opened.json()["data"]
        lines = [{"item_id": i, "counted_qty": 900 if j % 2 == 0 else 1100} for j, i in enumerate(mine)]
        recorded = await app.client.put(k.url(f"/{c['id']}/lines"), headers=h, json={"lines": lines})
        submitted = await app.client.post(k.url(f"/{c['id']}/submit"), headers=h, json={"version": c["version"]})
        c = submitted.json()["data"]
        posted = await app.client.post(k.url(f"/{c['id']}/post"), headers=h, json={"version": c["version"]})
        reads[f"{n}"] = {
            "count": count(await app.client.get(k.url(f"/{c['id']}"), headers=h)),
            "counts": count(await app.client.get(k.url(), headers=h)),
        }
        gone = await k.open(*mine)
        cancelled = await app.client.post(
            k.url(f"/{gone['id']}/cancel"), headers=h, json={"version": gone["version"], "reason": "count test"}
        )
        seen[f"{n}"] = {
            "open": count(opened),
            "record": count(recorded),
            "submit": count(submitted),
            "post": count(posted),
            "cancel": count(cancelled),
        }
    print(f"\ncount statements: {seen} reads: {reads}")  # noqa: T201
    assert seen == COUNTS, seen
    assert reads == {"1": READS, "3": READS}, reads
