"""
Statement counts of wastage and transfers (Phase 8b-2), from the access log's per-request counter (X-DB-Query-Count):
  - a dispatch / receive / cancel is pinned for 1 and 3 ingredients: inserts (lines, portions, batches, ledger
    rows) are multi-row; what grows is the per-row version-CAS UPDATEs (stock rows, batches touched): an N+1 shows;
  - a replayed dispatch (same Idempotency-Key) is a few reads and writes nothing;
  - one wastage entry grows by ONE statement per batch it takes from; the reads (one transfer, the lists, wastage +
    totals) are fixed whatever the size.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DbAppFactory
from tests.integration.inventory_support import item, outlet_inv
from tests.integration.purchasing_support import soon
from tests.integration.stock_moves_support import moves, tkey

pytestmark = pytest.mark.db

# Pinned (each ingredient here has THREE batches, all touched by the dispatch):
#   dispatch: 25 for one ingredient (8c-3a: + the free quantities read AFTER the locks, one statement); +5 per
#             extra one = its batches SELECT, its stock row UPDATE (version CAS) and one UPDATE per batch taken
#             (version CAS, per row); lines / portions / ledger rows are multi-row INSERTs;
#   replay:   5 (session, the key, the transfer + lines + portions read back): nothing written;
#   receive:  22 / 23 for 1 / 3 ingredients (new batches, ledger rows and portion updates are batched);
#   cancel:   18 / 22 (+2 per extra ingredient: its stock row and the one batch it goes back into).
#   8c-3b menu crossings: receive / cancel / wastage + 2 (the free quantities right after the stock locks, the
#   crossing check after the writes: one statement each, any number of items); dispatch + 1 (its own after-lock
#   free read IS the tracked one now: only the crossing check is new).
COUNTS = {
    "1": {"dispatch": 26, "replay": 5, "receive": 24, "cancel": 20},
    "3": {"dispatch": 36, "replay": 5, "receive": 25, "cancel": 24},
}
# one wastage entry: 15 + 1 per batch it takes from (that batch's UPDATE: version CAS, per row)
WASTE_BASE, WASTE_PER_BATCH = 15, 1
# one transfer: session, transfer, lines + items, portions; the list: session, the page; wastage: session, page, totals
READS = {"transfer": 4, "transfers": 2, "wastage": 3}


def count(resp: Any) -> int:
    assert resp.status_code < 300, resp.text
    return int(resp.headers["X-DB-Query-Count"])


async def test_transfer_steps_grow_per_item_never_per_batch(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    m = await moves(app)
    items = [await item(app, m.b.root, f"QM-{n}", rule="FIFO") for n in range(4)]
    for i in items:
        for _ in range(3):  # three batches each: a dispatch takes from all three (portions grow, not statements)
            await m.grn(i, 1000, 3000)
    seen: dict[str, dict[str, int]] = {}
    for n, mine in ((1, items[:1]), (3, items[1:])):
        lines = [(i, 2500) for i in mine]
        idem = tkey()
        sent = await m.send(*lines, idem=idem)
        t = sent.json()["data"]
        replay = await m.send(*lines, idem=idem)
        t2 = (await m.send(*[(i, 100) for i in mine])).json()["data"]
        got = await app.client.post(
            f"{outlet_inv(m.other)}/transfers/{t['id']}/receive",
            headers=m.b_manager.headers,
            json={"version": t["version"]},
        )
        gone = await app.client.post(
            f"{outlet_inv(m.a)}/transfers/{t2['id']}/cancel",
            headers=m.b.buyer.headers,
            json={"version": t2["version"], "reason": "count test"},
        )
        seen[f"{n}"] = {"dispatch": count(sent), "replay": count(replay), "receive": count(got), "cancel": count(gone)}
    print(f"\ntransfer statements: {seen}")  # noqa: T201
    assert seen == COUNTS, seen


async def test_wastage_and_reads_are_fixed(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True, RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)
    m = await moves(app)
    warm = await item(app, m.b.root, "QW-WARM")  # warm caches (permissions, item) before measuring
    await m.grn(warm, 1000, 25000, soon(3))
    await m.waste(warm, 10)
    seen: dict[int, dict[str, int]] = {}
    for n in (1, 2, 3, 6):
        chicken = await item(app, m.b.root, f"QW-{n}")
        for k in range(n):
            await m.grn(chicken, 1000, 25000, soon(3 + k))
        waste = await app.client.post(
            f"{outlet_inv(m.a)}/stock/{chicken}/wastage",
            headers=m.a_kitchen.headers,
            json={"qty": 1000 * n - 1, "reason": "SPOILED"},  # across all n batches
        )
        t = await m.sent((chicken, 1))
        seen[n] = {
            "waste": count(waste),
            "transfer": count(
                await app.client.get(f"{outlet_inv(m.a)}/transfers/{t['id']}", headers=m.b.buyer.headers)
            ),
            "transfers": count(await app.client.get(f"{outlet_inv(m.a)}/transfers", headers=m.b.buyer.headers)),
            "wastage": count(await app.client.get(f"{outlet_inv(m.a)}/wastage", headers=m.b.buyer.headers)),
        }
    print(f"\nwastage / read statements: {seen}")  # noqa: T201
    assert {n: seen[n]["waste"] for n in seen} == {n: WASTE_BASE + n * WASTE_PER_BATCH for n in seen}, seen
    for n in (1, 2, 3, 6):
        assert {k: v for k, v in seen[n].items() if k != "waste"} == READS, seen
