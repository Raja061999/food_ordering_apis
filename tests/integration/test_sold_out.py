"""
Sold out from stock (Phase 8c-3a, ADR 0038) on Postgres, through the API: the menu overlay, add-to-cart, the cart
and checkout ask the SAME SQL rule, so they agree:
  - boundaries in base units (free == need: AVAILABLE; one gram less: OUT_OF_STOCK), the scarcest ingredient decides,
    a combo needs the SUM of an ingredient shared by its components, a variant with no recipe is never sold out,
    expired batches do not count, an ACTIVE (HELD) hold reduces free stock and a released one gives it back;
  - the kitchen's manual switch ORs with stock (reason MANUAL first), the outlet's hours (OUTLET_CLOSED);
  - add-to-cart checks the REQUESTED quantity (409 OUT_OF_STOCK + max_line_qty, capped, + current_line_qty), a
    PATCH raise too, a lower is always allowed; a cart is never emptied: its line shows UNAVAILABLE /
    OUT_OF_STOCK and checkout answers the same 409 as the hold;
  - the cached menu is never stale: the overlay is fresh right after a sale while X-Cache says HIT;
  - no stock numbers leave the API (only max_line_qty, capped, and the line's own current_line_qty).
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import CART, db_val
from tests.integration.cart_support import item as cart_item
from tests.integration.checkout_support import Buyer, buyer, checkout, ready_shop
from tests.integration.coupon_support import ADMIN, CUSTOMER, Shop
from tests.integration.expiry_support import local_today
from tests.integration.inventory_support import adjust, item, recipe
from tests.integration.order_change_support import key

pytestmark = pytest.mark.db
STOCK_WORDS = ("on_hand", "reserved", "portions", "free", "expired", "qty_remaining", "need")


@pytest.fixture
async def sapp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(
        RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=100_000, RATE_LIMIT_DEFAULT=100_000, RATE_LIMIT_USER=100_000
    )


async def menu_variant(app: DbApp, s: Shop, variant: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    """(product card, its variant, X-Cache) from the outlet's product list."""
    resp = await app.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products", params={"limit": 50})
    assert resp.status_code == 200, resp.text
    for p in resp.json()["data"]["items"]:
        for v in p["variants"]:
            if v["id"] == variant:
                return p, v, resp.headers["x-cache"]
    raise AssertionError(f"variant {variant} not on the menu")


async def reason(app: DbApp, s: Shop, variant: str) -> str | None:
    _, v, _ = await menu_variant(app, s, variant)
    assert v["is_available"] == (v["availability"]["reason"] is None)
    r: str | None = v["availability"]["reason"]
    return r


async def add(app: DbApp, b: Buyer, s: Shop, variant: str, qty: int) -> Any:
    return await app.client.post(f"{CART}/items", headers=b.headers, json=cart_item(s.outlet, variant, qty))


async def line(app: DbApp, b: Buyer, variant: str) -> dict[str, Any]:
    resp = await app.client.get(CART, headers=b.headers)
    assert resp.status_code == 200, resp.text
    return next(ln for ln in resp.json()["data"]["lines"] if ln["variant_id"] == variant)


async def combo_of(app: DbApp, s: Shop, *components: tuple[str, int]) -> str:
    """A published COMBO of `components` (no recipe of its own) -> its variant id."""
    resp = await app.client.post(
        f"{ADMIN}/catalog/products",
        headers=s.root,
        json={
            "category_id": s.mains_cat,
            "name": "Feast",
            "is_veg": False,
            "kind": "COMBO",
            "hsn_code": "9963",
            "tax_class": "RESTAURANT_SERVICE",
            "variants": [{"sku": "FEAST", "label": "Feast", "price_paise": 49900, "mrp_paise": 52900}],
        },
    )
    assert resp.status_code == 201, resp.text
    combo = resp.json()["data"]
    items = [{"variant_id": v, "qty": q} for v, q in components]
    put = await app.client.put(
        f"{ADMIN}/catalog/products/{combo['id']}/combo-items", headers=s.root, json={"items": items}
    )
    assert put.status_code == 200, put.text
    assert (await app.client.post(f"{ADMIN}/catalog/products/{combo['id']}/publish", headers=s.root)).status_code == 200
    return str(combo["variants"][0]["id"])


async def manual(app: DbApp, s: Shop, variant: str, available: bool) -> None:
    resp = await app.client.put(
        f"{ADMIN}/outlets/{s.outlet}/overrides/{variant}",
        headers=s.root,
        json={"price_paise": None, "is_available": available},
    )
    assert resp.status_code == 200, resp.text


# ================================================================ the rule
async def test_boundaries_scarcest_ingredient_no_recipe_expired_and_holds(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    rice, salt = await item(sapp, root, "RICE", rule="FIFO"), await item(sapp, root, "SALT")
    await recipe(sapp, root, s.biryani_small, (rice, 300), (salt, 1))
    await adjust(sapp, root, s.outlet, rice, 299)
    await adjust(sapp, root, s.outlet, salt, 1)
    assert await reason(sapp, s, s.biryani_small) == "OUT_OF_STOCK"  # 299 g < 300 g: one gram short
    await adjust(sapp, root, s.outlet, rice, 1)
    assert await reason(sapp, s, s.biryani_small) is None  # free == need: available
    assert await reason(sapp, s, s.cola) is None  # no recipe: never sold out from stock
    await adjust(sapp, root, s.outlet, rice, 30_000)
    await adjust(sapp, root, s.outlet, salt, -1)  # the scarcest ingredient decides: no salt
    assert await reason(sapp, s, s.biryani_small) == "OUT_OF_STOCK"
    yesterday = await local_today(sapp, s.outlet) - timedelta(days=1)
    await adjust(sapp, root, s.outlet, salt, 5, expires_on=yesterday)  # expired salt does not count
    assert await reason(sapp, s, s.biryani_small) == "OUT_OF_STOCK"
    await adjust(sapp, root, s.outlet, salt, 2)  # 2 usable g: 2 portions
    b = await buyer(sapp, s, "+919810000001", (s.biryani_small, 2))
    resp = await checkout(sapp, b, key("holds"))
    assert resp.status_code == 201, resp.text  # its HELD hold takes both portions
    assert await reason(sapp, s, s.biryani_small) == "OUT_OF_STOCK"
    order = resp.json()["data"]["order"]["id"]
    cancel = await sapp.client.post(
        f"{CUSTOMER}/orders/{order}/cancel",
        headers={**b.headers, "Idempotency-Key": key("cancel")},
        json={"reason": "CUSTOMER_CHANGED_MIND"},
    )
    assert cancel.status_code == 200, cancel.text
    assert await reason(sapp, s, s.biryani_small) is None  # the RELEASED hold gave them back


async def test_a_combo_needs_the_sum_of_a_shared_ingredient(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_small, (chicken, 100))
    await recipe(sapp, root, s.biryani_large, (chicken, 200))
    feast = await combo_of(sapp, s, (s.biryani_small, 1), (s.biryani_large, 1))  # needs 300 g together
    await adjust(sapp, root, s.outlet, chicken, 299)
    assert await reason(sapp, s, s.biryani_small) is None  # each component alone can be made
    assert await reason(sapp, s, s.biryani_large) is None
    assert await reason(sapp, s, feast) == "OUT_OF_STOCK"  # but not both at once
    b = await buyer(sapp, s, "+919810000002")
    refused = await add(sapp, b, s, feast, 1)
    assert refused.status_code == 409 and refused.json()["data"] == {"max_line_qty": 0, "current_line_qty": 0}, (
        refused.text
    )
    await adjust(sapp, root, s.outlet, chicken, 1)
    assert await reason(sapp, s, feast) is None
    assert (await add(sapp, b, s, feast, 1)).status_code == 200
    assert (await checkout(sapp, b, key("feast"))).status_code == 201


async def test_manual_switch_ors_with_stock_and_comes_first(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_small, (chicken, 100))
    await adjust(sapp, root, s.outlet, chicken, 1000)
    await manual(sapp, s, s.biryani_small, False)
    assert await reason(sapp, s, s.biryani_small) == "MANUAL"  # stock is fine, the kitchen said no
    await adjust(sapp, root, s.outlet, chicken, -1000)
    assert await reason(sapp, s, s.biryani_small) == "MANUAL"  # both: MANUAL first
    await manual(sapp, s, s.biryani_small, True)
    assert await reason(sapp, s, s.biryani_small) == "OUT_OF_STOCK"
    await db_val(sapp.db, "UPDATE outlets SET is_open = false WHERE id = $1", uuid.UUID(s.outlet))
    p, v, _ = await menu_variant(sapp, s, s.cola)
    assert v["availability"] == {"available": False, "reason": "OUTLET_CLOSED"} and v["is_available"] is True
    assert p["availability"]["reason"] == "OUTLET_CLOSED"


# ================================================================ add-to-cart, the cart, checkout
async def test_add_and_raise_check_the_requested_quantity_and_the_cart_is_never_emptied(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_small, (chicken, 100))
    await adjust(sapp, root, s.outlet, chicken, 300)  # 3 portions
    b = await buyer(sapp, s, "+919810000003")
    too_many = await add(sapp, b, s, s.biryani_small, 5)
    assert too_many.status_code == 409, too_many.text
    body = too_many.json()
    assert body["errors"][0]["code"] == "OUT_OF_STOCK" and body["data"] == {"max_line_qty": 3, "current_line_qty": 0}
    assert (await add(sapp, b, s, s.biryani_small, 2)).status_code == 200
    assert (await add(sapp, b, s, s.biryani_small, 2)).status_code == 409  # 2 in the cart + 2 > 3
    version = (await sapp.client.get(CART, headers=b.headers)).json()["data"]["version"]
    raise_ = await sapp.client.patch(
        f"{CART}/items/{s.biryani_small}", headers=b.headers, json={"qty": 4, "version": version}
    )
    assert raise_.status_code == 409 and raise_.json()["data"] == {"max_line_qty": 3, "current_line_qty": 2}, (
        raise_.text
    )
    await adjust(sapp, root, s.outlet, chicken, 1200)  # 15 portions: more than the answer may reveal
    capped = await add(sapp, b, s, s.biryani_small, 16)  # 2 + 16 > 15
    assert capped.status_code == 409 and capped.json()["data"] == {
        "max_line_qty": 10,
        "current_line_qty": 2,
    }  # CART_STOCK_DISPLAY_MAX
    await adjust(sapp, root, s.outlet, chicken, -1500)  # the kitchen used everything: the cart keeps its line
    assert await line(sapp, b, s.biryani_small) == {**(await line(sapp, b, s.biryani_small)), "available": False}
    assert (await line(sapp, b, s.biryani_small))["reason"] == "OUT_OF_STOCK"
    version = (await sapp.client.get(CART, headers=b.headers)).json()["data"]["version"]
    lower = await sapp.client.patch(
        f"{CART}/items/{s.biryani_small}", headers=b.headers, json={"qty": 1, "version": version}
    )
    assert lower.status_code == 200, lower.text  # lowering is always allowed
    refused = await checkout(sapp, b, key("empty-shelf"))
    assert refused.status_code == 409 and refused.json()["errors"][0]["code"] == "OUT_OF_STOCK", refused.text


async def test_the_menu_is_right_after_a_sale_while_the_cache_says_hit(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_small, (chicken, 100))
    await adjust(sapp, root, s.outlet, chicken, 100)  # ONE portion
    await menu_variant(sapp, s, s.biryani_small)  # fill the cache
    p, v, cache = await menu_variant(sapp, s, s.biryani_small)
    assert cache == "HIT" and v["availability"]["available"] is True and p["is_available"] is True
    b = await buyer(sapp, s, "+919810000004", (s.biryani_small, 1))
    assert (await checkout(sapp, b, key("last"))).status_code == 201  # the last portion is held
    p, v, cache = await menu_variant(sapp, s, s.biryani_small)
    assert cache == "HIT"  # the cached payload was not invalidated (8c-3b) ...
    assert v["availability"] == {"available": False, "reason": "OUT_OF_STOCK"}  # ... and the menu is right anyway
    detail = await sapp.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products/{p['id']}")
    d = next(x for x in detail.json()["data"]["variants"] if x["id"] == s.biryani_small)
    assert d["availability"]["reason"] == "OUT_OF_STOCK"
    tree = await sapp.client.get(f"{CUSTOMER}/outlets/{s.outlet}/menu", params={"include_products": True})
    assert tree.status_code == 200


async def test_no_stock_numbers_leave_the_api(sapp: DbApp) -> None:
    s = await ready_shop(sapp)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_small, (chicken, 100))
    await adjust(sapp, root, s.outlet, chicken, 250)
    b = await buyer(sapp, s, "+919810000005")
    bodies = [
        (await sapp.client.get(f"{CUSTOMER}/outlets/{s.outlet}/products")).json(),
        (await sapp.client.get(f"{CUSTOMER}/outlets/{s.outlet}/menu", params={"include_products": True})).json(),
        (await add(sapp, b, s, s.biryani_small, 9)).json(),
        (await sapp.client.get(CART, headers=b.headers)).json(),
    ]
    for body in bodies:
        text = json.dumps(body)
        assert not any(f'"{w}"' in text for w in STOCK_WORDS), text[:300]
        # the stock (250 g on hand, 150 g after a portion) never appears as a NUMBER (ids may contain the digits)
        assert not {250, 150} & set(_numbers(body)), text[:300]
    assert bodies[2]["data"] == {"max_line_qty": 2, "current_line_qty": 0}


async def test_an_out_of_stock_cart_below_the_minimum_order_answers_out_of_stock(sapp: DbApp) -> None:
    """Found live: the unavailable line leaves the totals, so MIN_ORDER appears too; stock is the cause to report."""
    s = await ready_shop(sapp, min_order=30000)
    root = s.root
    chicken = await item(sapp, root, "CHICKEN")
    await recipe(sapp, root, s.biryani_large, (chicken, 100))
    await adjust(sapp, root, s.outlet, chicken, 200)
    b = await buyer(sapp, s, "+919810000006", (s.biryani_large, 2))  # 2 x 34900: above the minimum
    await adjust(sapp, root, s.outlet, chicken, -150)
    cart = (await sapp.client.get(CART, headers=b.headers)).json()["data"]
    issues = cart["pricing"]["blocking_issues"]
    assert [i["code"] for i in issues] == ["OUT_OF_STOCK", "MIN_ORDER"]  # BLOCKING_PRIORITY
    assert issues[1]["detail"]["caused_by"] == "OUT_OF_STOCK"  # 2 x 34900 excluded >= the 30000 shortfall
    refused = await checkout(sapp, b, key("min-order"))
    body = refused.json()
    assert refused.status_code == 409 and [e["code"] for e in body["errors"]] == ["OUT_OF_STOCK", "MIN_ORDER"]
    assert "caused_by=OUT_OF_STOCK" in body["errors"][1]["detail"], refused.text


def _numbers(node: Any) -> list[int]:
    """Every integer value in a JSON document (not inside strings)."""
    if isinstance(node, bool):
        return []
    if isinstance(node, int):
        return [node]
    if isinstance(node, dict):
        return [n for v in node.values() for n in _numbers(v)]
    if isinstance(node, list):
        return [n for v in node for n in _numbers(v)]
    return []
