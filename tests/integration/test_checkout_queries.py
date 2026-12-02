"""
Statement count of POST /checkout (5b-1): FIXED for 1 line and 10 lines of different products / categories /
overrides (no N+1: order lines are one multi-row INSERT), pinned so a regression shows; a replay is ONE statement.
  no coupon: 31  =  key lookups (2) + pricing (3) + address + customer + saga + key (4) + 4 steps x (lock_timeout,
                    saga row lock, step work, state write)  + the final answer read
                    (32 until 5c: the placement then UPDATEd the new order's event_version right after its INSERT,
                    a second statement and a second version for every order; now decided before the INSERT)
             8a: +1 in every column: the reserve step resolves the lines' recipes (ONE statement for any number of
                 lines); nothing is tracked here, so no hold probe, lock or hold row follows
  coupon:    49  =  the above + reserve (by-key probe, lock_timeout, coupon lock, expiry sweep, insert, counters) +
                    COD redeem (lookup, lock_timeout, coupon lock, expiry sweep, redemption lock, counters, update,
                    refresh) + the coupon loader / prior orders in pricing
"""

from __future__ import annotations

import pytest

from tests.conftest import DbAppFactory
from tests.integration.cart_support import CART
from tests.integration.checkout_support import buyer, checkout, ready_shop, shown_hash
from tests.integration.coupon_support import insert_coupon
from tests.integration.test_cart_pricing_queries import _diverse_catalog

pytestmark = pytest.mark.db
# (method, coupon) -> (statements of the checkout request, statements of a same-key replay)
#   COD: 201 at once; replay = the stored answer (1).
#   ONLINE (5b-2): 202 at PAYMENT_PENDING. The mock provider has its OWN pool (ADR 0022), so its statements are not
#   the request's (a real provider is one HTTP call). A replay while pending = 7 (key lookups, parked check, key + saga
#   + intent read), never re-running a step.
EXPECTED = {
    ("COD", False): (32, 1),
    ("COD", True): (50, 1),
    ("ONLINE", False): (24, 7),
    ("ONLINE", True): (34, 7),
}


@pytest.mark.parametrize(("method", "coupon"), list(EXPECTED), ids=lambda v: str(v).lower())
async def test_checkout_statement_count_is_fixed(make_db_app: DbAppFactory, method: str, coupon: bool) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True)
    s = await ready_shop(app)
    variants = await _diverse_catalog(app, s.root, s.outlet, 10)
    await insert_coupon(app.db, "TENOFF")
    seen: dict[int, tuple[int, int]] = {}
    for n, phone in ((1, "+919876543201"), (10, "+919876543202")):
        b = await buyer(app, s, phone, *((v, 1) for v in variants[:n]))
        if coupon:
            applied = await app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": "TENOFF"})
            assert applied.json()["data"]["applied"] is True
        shown = await shown_hash(app, b)  # also warms the auth guard's per-token cache
        placed = await checkout(app, b, f"key-count-{n:05d}", pricing_hash=shown, method=method)
        assert placed.status_code == (201 if method == "COD" else 202), placed.text
        replay = await checkout(app, b, f"key-count-{n:05d}", pricing_hash=shown, method=method)
        seen[n] = (int(placed.headers["X-DB-Query-Count"]), int(replay.headers["X-DB-Query-Count"]))
    print(f"\ncheckout {method} coupon={coupon}: 1 line {seen[1]}, 10 lines {seen[10]} (checkout, replay)")  # noqa: T201
    assert seen[1] == seen[10] == EXPECTED[(method, coupon)], seen
