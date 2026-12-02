"""
Statement counts of the 5c endpoints (G10), read from the access log's per-request counter (X-DB-Query-Count): FIXED
for 1 line and 10 lines of different products / categories / overrides (one catalog statement for all lines, one
multi-row INSERT for the new lines), pinned so a regression shows. A replay with the same key is the key lookup only.
"""

from __future__ import annotations

import pytest

from tests.conftest import DbAppFactory
from tests.integration.checkout_support import ready_shop
from tests.integration.order_change_support import Placed, cancel, detail, key, modify, place, preview
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db

# coupon -> (preview, modify, modify replay, cancel, cancel replay)
#   preview  5 = order + DB clock, lines, catalog (ALL lines, 1), destination zone       (+2: coupon row, its scopes)
#            + 1 (8c-3b, decision 4: the stock check's recipe needs; untracked lines stop there. Tracked: + the hold,
#            its lines and the shortage = + 4, the same for 1 and 10 lines)
#   modify  15 = key replay probe, lock_timeout, order FOR UPDATE + clock, key under the lock, lines, catalog, zone,
#                revision INSERT, lines DELETE, lines INSERT (one multi-row), order UPDATE (version CAS), refresh,
#                timeline, key INSERT, outbox INSERT
#                (+7: coupon row + scopes in pricing; adjust = lookup, lock_timeout, coupon FOR UPDATE, use, UPDATE)
#   cancel  11 = key probe, lock_timeout, order FOR UPDATE, key under the lock, lines, status CAS UPDATE, refresh,
#                status-log INSERT, timeline, key INSERT, outbox INSERT
#                (+7: release = lookup, lock_timeout, coupon FOR UPDATE, use, counters UPDATE, use UPDATE, refresh)
#   8a: modify +2 (the order's stock hold by key, the new lines' recipes: ONE statement), cancel +1 (the hold by key;
#       nothing tracked here, so no stock row is locked)
#   a replay (same key + body) = 1: the key lookup, before any lock
EXPECTED: dict[bool, tuple[int, int, int, int, int]] = {
    False: (5, 17, 1, 12, 1),
    True: (7, 24, 1, 19, 1),
}


def count(resp: object) -> int:
    return int(resp.headers["X-DB-Query-Count"])  # type: ignore[attr-defined]


@pytest.mark.parametrize("coupon", [False, True], ids=["no_coupon", "coupon"])
async def test_preview_modify_cancel_statement_counts_are_fixed(make_db_app: DbAppFactory, coupon: bool) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True)
    s = await ready_shop(app)
    variants = await _diverse_catalog(app, s.root, s.outlet, 11)
    seen: dict[int, tuple[int, ...]] = {}
    for n, phone in ((1, "+919876543201"), (10, "+919876543202")):
        p: Placed = await place(
            app, phone, *((v, 1) for v in variants[:n]), shop=s, coupon="TENOFF" if coupon else None
        )
        wanted = [(v, 2) for v in variants[:n]]  # every line changes quantity: all repriced
        shown = await preview(app, p, wanted)
        assert shown.status_code == 200, shown.text
        idem = key("count")
        done = await modify(app, p, wanted, idem=idem, pricing_hash=shown.json()["data"]["pricing_hash"])
        assert done.status_code == 200, done.text
        again = await modify(app, p, wanted, idem=idem, pricing_hash=shown.json()["data"]["pricing_hash"])
        p.detail = await detail(app, p.buyer, p.order_id)
        c_key = key("count-cancel")
        gone = await cancel(app, p, idem=c_key)
        assert gone.status_code == 200, gone.text
        gone_again = await cancel(app, p, idem=c_key)
        seen[n] = (count(shown), count(done), count(again), count(gone), count(gone_again))
    print(f"\norder changes coupon={coupon}: 1 line {seen[1]}, 10 lines {seen[10]}")  # noqa: T201
    assert seen[1] == seen[10] == EXPECTED[coupon], seen
