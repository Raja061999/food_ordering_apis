"""
Statement budget of the priced cart (5a-2): GET /cart runs a FIXED number of statements on every path, identical for
1 line and for 30 lines of 30 different products in 30 different (nested) categories, half of them with outlet
overrides. Read from X-DB-Query-Count AND from the access log's `query_count` (the production signal).
  customer, default address, no coupon      : (1) cart (2) lines (3) outlet+address+zone            = 3
  customer, coupon, default address         : + (4) coupon scopes + usage (linked identities)
                                              + (5) prior orders of the identity (5b OrderHistory)  = 5
  customer, coupon, explicit address_id     : same 5 (the given address replaces the default lookup)
  guest                                     : 3 (no address, no coupon possible)
  customer without any address              : 3 (NO_ADDRESS: the address lookup is part of statement 3)
  ineligible coupon (applicable=false)      : 5 (same statements as a live coupon)
  closed outlet / unavailable item          : 3 (blocking issues never add statements)
  empty cart                                : 1
Budget from the spec: <= 6 including auth (the auth guard's per-token lookup is warmed first, as in validate's test).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from structlog.testing import capture_logs

from app.common.ids import uuid7
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, GUEST, add_zone, address_body, guest, item, new_guest_cart
from tests.integration.coupon_support import _category, _product, customer, insert_coupon, shop, sql
from tests.integration.test_cart_pricing import open_all_week

pytestmark = pytest.mark.db
BUDGET = 6
EXPECTED = {
    "customer": 3,
    "customer_coupon": 5,
    "customer_coupon_address_id": 5,
    "guest": 3,
    "no_address": 3,
    "ineligible_coupon": 5,
    "closed_outlet": 3,
    "unavailable_item": 3,
    "empty": 1,
}


async def _diverse_catalog(app: DbApp, root: dict[str, str], outlet: str, n: int, start: int = 0) -> list[str]:
    """n products in n categories (chains up to 4 deep), one variant each; every other one has an outlet override."""
    variants: list[str] = []
    parent: str | None = None
    for i in range(start, start + n):
        parent = None if i % 4 == 0 else parent  # a new root every 4 categories
        cat = await _category(app, root, f"Cat {i:02d}", parent)
        parent = cat
        (variant,) = await _product(app, root, cat, f"Dish {i:02d}", [(f"SKU-{i:02d}", 10000 + 100 * i)])
        variants.append(variant)
        if i % 2:
            await sql(
                app.db,
                "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, price_paise, is_available, version)"
                " VALUES ($1, $2, $3, $4, true, 1)",
                uuid7(),
                uuid.UUID(outlet),
                uuid.UUID(variant),
                9000 + i,
            )
    return variants


async def _break(app: DbApp, outlet: str, variant: str, path: str) -> None:
    """Turn a built cart into the path's state: dead coupon, closed outlet or an unavailable line."""
    if path == "ineligible_coupon":
        await sql(app.db, "UPDATE coupons SET min_order_paise = 10000000 WHERE code = 'TENOFF'")
    if path == "closed_outlet":
        await sql(app.db, "DELETE FROM outlet_timings")
    if path == "unavailable_item":
        await sql(
            app.db,
            "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, is_available, version)"
            " VALUES ($1, $2, $3, false, 1)"
            " ON CONFLICT (outlet_id, variant_id) DO UPDATE SET is_available = false",
            uuid7(),
            uuid.UUID(outlet),
            uuid.UUID(variant),
        )


async def _count(app: DbApp, headers: dict[str, str], url: str, params: dict[str, Any] | None = None) -> int:
    with capture_logs() as logs:
        resp = await app.client.get(url, headers=headers, params=params or {})
    assert resp.status_code == 200, resp.text
    access = next(e for e in logs if e["event"] == "http.request")
    header = int(resp.headers["X-DB-Query-Count"])
    assert access["query_count"] == header  # the access log reports the same number
    print(f"{url} {params or ''} lines={len(resp.json()['data']['lines'])} query_count={header}")  # noqa: T201
    return header


@pytest.mark.parametrize("path", list(EXPECTED))
async def test_get_cart_statement_count_is_fixed(make_db_app: DbAppFactory, path: str) -> None:
    app = await make_db_app(EXPOSE_DB_HEADERS=True)
    s = await shop(app)
    await open_all_week(app.db, s.outlet)
    await add_zone(app, s)
    variants = await _diverse_catalog(app, s.root, s.outlet, 30)
    await insert_coupon(app.db, "TENOFF")

    # build BOTH carts first (1 line and 30 lines), then break them the way the path needs, then measure
    carts: dict[int, tuple[dict[str, str], str, dict[str, Any] | None]] = {}
    for n, phone in ((1, "+919876543201"), (30, "+919876543202")):
        params: dict[str, Any] | None = None
        if path == "guest":
            h, url = guest(await new_guest_cart(app)), GUEST
        else:
            (h, _), url = await customer(app, phone=phone), CART
            if path != "no_address":
                resp = await app.client.post(CUSTOMER_ADDRESSES, headers=h, json=address_body())
                assert resp.status_code == 201, resp.text
                if path == "customer_coupon_address_id":
                    params = {"address_id": resp.json()["data"]["id"]}
        if path != "empty":
            for variant in variants[:n]:
                added = await app.client.post(f"{url}/items", headers=h, json=item(s.outlet, variant))
                assert added.status_code == 200, added.text
        if path.startswith("customer_coupon") or path == "ineligible_coupon":
            applied = await app.client.put(f"{CART}/coupon", headers=h, json={"code": "TENOFF"})
            assert applied.json()["data"]["applied"] is True, applied.text
        carts[n] = (h, url, params)

    await _break(app, s.outlet, variants[0], path)

    counts: dict[int, int] = {}
    for n, (h, url, params) in carts.items():
        await app.client.get(url, headers=h)  # warm the auth guard's per-token principal cache
        counts[n] = await _count(app, h, url, params)
        if path in PATH_ISSUE:
            cart = (await app.client.get(url, headers=h, params=params or {})).json()["data"]
            found = [i["code"] for i in cart["pricing"]["blocking_issues"]]
            found += [str(cart["coupon"]["reason"])] if cart["coupon"] else []
            assert PATH_ISSUE[path] in found, found  # the path really is the one it claims to measure

    assert counts[1] == counts[30] == EXPECTED[path] <= BUDGET, counts


CUSTOMER_ADDRESSES = "/api/v1/customer/addresses"
PATH_ISSUE = {
    "no_address": "NO_ADDRESS",
    "ineligible_coupon": "MIN_ORDER",
    "closed_outlet": "OUTLET_CLOSED",
    "unavailable_item": "UNAVAILABLE_ITEM",
}
