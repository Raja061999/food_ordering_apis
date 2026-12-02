"""
Priced GET /cart on a real Postgres + PostGIS (5a-2): the same cart intra- vs inter-state under both place-of-supply
rules, unavailable lines excluded, the attached coupon re-evaluated (stays attached, applicable=false, masked),
outlet hours (overnight window from yesterday, holidays) on the DB clock in the outlet's timezone, zones
(inside / outside / no address / minimum order), IDOR on address_id, guest carts, and coupon parity with
POST /coupons/validate (every outcome x linked / unlinked identity).
"""

from __future__ import annotations

import uuid
from datetime import time
from typing import Any

import pytest

from app.common.ids import uuid7
from tests.conftest import DbApp, DbAppFactory, ScratchDb
from tests.integration.cart_support import (
    ADDRESSES,
    CART,
    GUEST,
    INSIDE,
    OUTSIDE,
    add_zone,
    address_body,
    db_val,
    guest,
    item,
    new_guest_cart,
)
from tests.integration.coupon_support import ADMIN, Shop, customer, insert_coupon, insert_customers, shop, sql
from tests.integration.test_coupons import VALIDATE, _scenario

pytestmark = pytest.mark.db
A, B = "+919876543201", "+919876543202"


# ------------------------------------------------------------------ helpers
async def open_all_week(db: ScratchDb, outlet: str) -> None:
    """Two windows a day covering 24 h: 00:00-12:00 and 12:00-00:00 (overnight)."""
    for weekday in range(7):
        for opens, closes in (("00:00", "12:00"), ("12:00", "00:00")):
            await sql(
                db,
                "INSERT INTO outlet_timings (id, outlet_id, weekday, opens_at, closes_at)"
                " VALUES ($1, $2, $3, $4::time, $5::time)",
                uuid7(),
                uuid.UUID(outlet),
                weekday,
                _t(opens),
                _t(closes),
            )


def _t(hhmm: str) -> time:
    return time.fromisoformat(hhmm)


async def priced_shop(app: DbApp, *, min_order: int = 0) -> Shop:
    s = await shop(app)
    await open_all_week(app.db, s.outlet)
    await add_zone(app, s, fee=4000, min_order=min_order)
    return s


async def add_address(app: DbApp, h: dict[str, str], **kw: Any) -> str:
    resp = await app.client.post(ADDRESSES, headers=h, json=address_body(**kw))
    assert resp.status_code == 201, resp.text
    return str(resp.json()["data"]["id"])


async def add(app: DbApp, h: dict[str, str], body: dict[str, Any], url: str = CART) -> None:
    resp = await app.client.post(f"{url}/items", headers=h, json=body)
    assert resp.status_code == 200, resp.text


async def get(app: DbApp, h: dict[str, str], url: str = CART, expect: int = 200, **params: Any) -> dict[str, Any]:
    resp = await app.client.get(url, headers=h, params=params)
    assert resp.status_code == expect, resp.text
    data: dict[str, Any] = resp.json()["data"] if expect == 200 else resp.json()["errors"][0]
    return data


def issues(cart: dict[str, Any]) -> list[str]:
    return [i["code"] for i in cart["pricing"]["blocking_issues"]]


def fee(cart: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(f for f in cart["pricing"]["fees"] if f["kind"] == kind)


async def make_combo(app: DbApp, s: Shop) -> str:
    """A published COMBO 'Biryani Meal' (21900) of biryani_small + cola; returns its variant id."""
    resp = await app.client.post(
        f"{ADMIN}/catalog/products",
        headers=s.root,
        json={
            "category_id": s.mains_cat,
            "name": "Biryani Meal",
            "is_veg": False,
            "kind": "COMBO",
            "hsn_code": "9963",
            "tax_class": "RESTAURANT_SERVICE",
            "variants": [
                {"sku": "MEAL", "label": "Meal", "price_paise": 21900, "mrp_paise": 23900, "cost_paise": 9000}
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    combo = resp.json()["data"]
    items = [{"variant_id": s.biryani_small, "qty": 1}, {"variant_id": s.cola, "qty": 1}]
    put = await app.client.put(
        f"{ADMIN}/catalog/products/{combo['id']}/combo-items", headers=s.root, json={"items": items}
    )
    assert put.status_code == 200, put.text
    pub = await app.client.post(f"{ADMIN}/catalog/products/{combo['id']}/publish", headers=s.root)
    assert pub.status_code == 200, pub.text
    meal = str(pub.json()["data"]["variants"][0]["id"])

    return meal


# ------------------------------------------------------------------ GST: intra vs inter, both rules
@pytest.mark.parametrize("rule", ["DESTINATION", "OUTLET"])
async def test_same_cart_intra_and_inter_state(make_db_app: DbAppFactory, rule: str) -> None:
    app = await make_db_app(PLACE_OF_SUPPLY_RULE=rule)
    s = await priced_shop(app)
    h, _ = await customer(app, phone=A)
    await add_address(app, h, label="Home", state="29")
    mumbai = await add_address(app, h, label="Office", state="27")  # same point (inside the zone), state 27
    await add(app, h, item(s.outlet, s.biryani_small))

    intra = (await get(app, h))["pricing"]  # default address (Home, 29)
    # 19900 x 500 / 10500 = 947.62 -> 948 = 474 + 474; packaging 48 (24 + 24); delivery 190 (95 + 95)
    assert intra["lines"][0]["tax"] == {
        "rate_bps": 500,
        "taxable_paise": 18952,
        "cgst_paise": 474,
        "sgst_paise": 474,
        "igst_paise": 0,
        "tax_paise": 948,
    }
    assert (intra["supply_kind"], intra["place_of_supply_state"]) == ("INTRA_STATE", "29")
    assert (intra["cgst_paise"], intra["sgst_paise"], intra["igst_paise"]) == (593, 593, 0)
    assert intra["grand_total_paise"] == 19900 + 1000 + 4000 and intra["checkout_ready"] is True

    inter = (await get(app, h, address_id=mumbai))["pricing"]
    if rule == "DESTINATION":  # place of supply = Maharashtra -> IGST, same amounts
        assert (inter["supply_kind"], inter["place_of_supply_state"]) == ("INTER_STATE", "27")
        assert (inter["cgst_paise"], inter["sgst_paise"], inter["igst_paise"]) == (0, 0, 1186)
    else:  # OUTLET rule: always the outlet's state
        assert (inter["supply_kind"], inter["place_of_supply_state"]) == ("INTRA_STATE", "29")
        assert (inter["cgst_paise"], inter["sgst_paise"], inter["igst_paise"]) == (593, 593, 0)
    assert inter["grand_total_paise"] == intra["grand_total_paise"]  # inclusive: the customer pays the same
    assert (inter["pricing_hash"] != intra["pricing_hash"]) is (rule == "DESTINATION")


# ------------------------------------------------------------------ lines and coupon
async def test_unavailable_item_is_listed_but_excluded(db_app: DbApp) -> None:
    s = await priced_shop(db_app)
    h, _ = await customer(db_app, phone=A)
    await add_address(db_app, h)
    await add(db_app, h, item(s.outlet, s.biryani_small))
    await add(db_app, h, item(s.outlet, s.cola, 2))
    await sql(
        db_app.db,
        "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, is_available, version)"
        " VALUES ($1, $2, $3, false, 1)",
        uuid7(),
        uuid.UUID(s.outlet),
        uuid.UUID(s.cola),
    )
    cart = await get(db_app, h)
    cola = next(ln for ln in cart["pricing"]["lines"] if ln["variant_id"] == s.cola)
    assert (cola["available"], cola["unavailable_reason"], cola["tax"], cola["total_paise"]) == (
        False,
        "UNAVAILABLE_AT_OUTLET",
        None,
        0,
    )
    assert issues(cart) == ["UNAVAILABLE_ITEM"] and cart["pricing"]["checkout_ready"] is False
    assert cart["pricing"]["items_subtotal_paise"] == 19900  # the cola (2 x 5000) counts nowhere
    assert cart["pricing"]["grand_total_paise"] == 19900 + 1000 + 4000


async def test_ineligible_coupon_stays_attached_with_applicable_false(db_app: DbApp) -> None:
    s = await priced_shop(db_app)
    coupon_id = await insert_coupon(db_app.db, "TENOFF")
    h, _ = await customer(db_app, phone=A)
    await add_address(db_app, h)
    await add(db_app, h, item(s.outlet, s.biryani_small))
    assert (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "TENOFF"})).json()["data"]["applied"]
    live = await get(db_app, h)
    assert live["coupon"]["applicable"] is True and live["pricing"]["item_discount_paise"] == 1990  # 10 % of 19900

    await sql(db_app.db, "UPDATE coupons SET min_order_paise = 50000 WHERE id = $1", coupon_id)
    dead = await get(db_app, h)
    assert dead["coupon"] == {
        "code": "TENOFF",
        "evaluated": True,
        "applicable": False,
        "reason": "MIN_ORDER",
        "detail": {"shortfall_paise": 30100},
        "item_discount_paise": 0,
        "delivery_discount_paise": 0,
    }
    assert dead["pricing"]["item_discount_paise"] == 0 and dead["pricing"]["checkout_ready"] is True
    assert await db_val(db_app.db, "SELECT applied_coupon_id FROM carts") == coupon_id  # still attached

    await sql(db_app.db, "UPDATE coupons SET status = 'INACTIVE' WHERE id = $1", coupon_id)
    masked = (await get(db_app, h))["coupon"]
    assert (masked["applicable"], masked["reason"], masked["detail"]) == (False, "COUPON_INVALID", {})


# ------------------------------------------------------------------ outlet hours (DB clock, outlet timezone)
async def _local_today(db: ScratchDb) -> tuple[int, Any]:
    """(ISO weekday 0 = Monday, local date) of the DB clock in Asia/Kolkata."""
    weekday = await db_val(db, "SELECT (extract(isodow FROM now() AT TIME ZONE 'Asia/Kolkata'))::int - 1")
    today = await db_val(db, "SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date")
    return int(weekday), today


async def test_outlet_hours_overnight_window_and_holidays(db_app: DbApp) -> None:
    s = await shop(db_app)
    await add_zone(db_app, s)
    h, _ = await customer(db_app, phone=A)
    await add_address(db_app, h)
    await add(db_app, h, item(s.outlet, s.cola))
    outlet = uuid.UUID(s.outlet)
    assert issues(await get(db_app, h)) == ["OUTLET_CLOSED"]  # no timings at all

    # ONE window: it opened YESTERDAY at 23:59:59 and runs past midnight until today 23:59:58 (overnight)
    weekday, today = await _local_today(db_app.db)
    await sql(
        db_app.db,
        "INSERT INTO outlet_timings (id, outlet_id, weekday, opens_at, closes_at)"
        " VALUES ($1, $2, $3, '23:59:59', '23:59:58')",
        uuid7(),
        outlet,
        (weekday - 1) % 7,
    )
    assert issues(await get(db_app, h)) == []  # open: inside yesterday's overnight window

    # a holiday YESTERDAY cancels the window that started yesterday
    holiday = "INSERT INTO outlet_holidays (id, outlet_id, day) VALUES ($1, $2, $3::date - $4::int)"
    await sql(db_app.db, holiday, uuid7(), outlet, today, 1)
    assert issues(await get(db_app, h)) == ["OUTLET_CLOSED"]

    # all-day windows + a holiday TODAY: still closed
    await sql(db_app.db, "DELETE FROM outlet_holidays")
    await open_all_week(db_app.db, s.outlet)
    assert issues(await get(db_app, h)) == []
    await sql(db_app.db, holiday, uuid7(), outlet, today, 0)
    assert issues(await get(db_app, h)) == ["OUTLET_CLOSED"]


# ------------------------------------------------------------------ zones and addresses
async def test_zone_inside_outside_no_address_and_min_order(db_app: DbApp) -> None:
    s = await priced_shop(db_app, min_order=25000)
    h, _ = await customer(db_app, phone=A)
    await add(db_app, h, item(s.outlet, s.biryani_small))

    none = await get(db_app, h)
    assert issues(none) == ["NO_ADDRESS"] and none["address"] is None
    assert fee(none, "DELIVERY")["gross_paise"] == 0
    assert none["pricing"]["totals_complete"] is False and none["pricing"]["place_of_supply_assumed"] is True

    far = await add_address(db_app, h, label="Far", at=OUTSIDE)
    out = await get(db_app, h)
    assert out["address"] == {"id": far, "serviceable": False}
    assert issues(out) == ["NOT_SERVICEABLE"] and fee(out, "DELIVERY")["gross_paise"] == 0

    near = await add_address(db_app, h, label="Near", at=INSIDE)
    inside = await get(db_app, h, address_id=near)
    assert inside["address"] == {"id": near, "serviceable": True}
    assert fee(inside, "DELIVERY")["gross_paise"] == 4000
    # the zone minimum (25000) on the pre-discount subtotal 19900 -> shortfall 5100
    assert inside["pricing"]["blocking_issues"] == [
        {"code": "MIN_ORDER", "detail": {"min_order_paise": 25000, "shortfall_paise": 5100}}
    ]
    assert inside["pricing"]["totals_complete"] is True and inside["pricing"]["checkout_ready"] is False


async def test_address_id_of_another_customer_is_not_found(db_app: DbApp) -> None:
    s = await priced_shop(db_app)
    h, _ = await customer(db_app, phone=A)
    other, _ = await customer(db_app, phone=B)
    theirs = await add_address(db_app, other)
    await add(db_app, h, item(s.outlet, s.cola))
    err = await get(db_app, h, expect=404, address_id=theirs)
    assert err["code"] == "NOT_FOUND"
    assert (await get(db_app, h, expect=404, address_id=str(uuid7())))["code"] == "NOT_FOUND"  # same answer


async def test_guest_cart_is_priced_without_address_or_coupon(db_app: DbApp) -> None:
    s = await priced_shop(db_app)
    token = await new_guest_cart(db_app)
    await add(db_app, guest(token), item(s.outlet, s.biryani_large), url=GUEST)
    cart = await get(db_app, guest(token), url=GUEST)
    assert issues(cart) == ["NO_ADDRESS"] and cart["coupon"] is None
    assert cart["pricing"]["grand_total_paise"] == 34900 + 1000 and cart["pricing"]["rounding_strategy"] == "half_up"


# ------------------------------------------------------------------ parity with POST /coupons/validate
OUTCOMES = [
    ("inactive", "COUPON_INVALID"),
    ("wrong_outlet", "COUPON_INVALID"),
    ("not_yet_valid", "COUPON_INVALID"),
    ("expired", "EXPIRED"),
    ("min_order", "MIN_ORDER"),
    ("no_eligible_items", "NO_ELIGIBLE_ITEMS"),
    ("limit_reached", "USAGE_LIMIT_REACHED"),
    ("valid", None),
]


@pytest.mark.parametrize(("outcome", "reason"), OUTCOMES)
@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
async def test_cart_coupon_matches_validate(
    make_db_app: DbAppFactory, outcome: str, reason: str | None, linked: bool
) -> None:
    """The priced cart's loader (attached coupon by id) and validate's (by code) feed the SAME engine: same answer."""
    app = await make_db_app()
    s = await priced_shop(app)
    h, cid = await customer(app, phone=A)
    if linked:
        ghosts = await insert_customers(app.db, 2)
        await sql(app.db, "UPDATE customers SET deleted_at = now(), phone = NULL WHERE id = ANY($1::uuid[])", ghosts)
        await sql(app.db, "UPDATE customers SET linked_customer_ids = $1::uuid[] WHERE id = $2", ghosts, cid)
    code = await _scenario(app, s, outcome)
    await add(app, h, item(s.outlet, s.biryani_large))
    # attach directly (apply is strict and would refuse most outcomes): the cart re-evaluates whatever is attached
    await sql(app.db, "UPDATE carts SET applied_coupon_id = (SELECT id FROM coupons WHERE code = $1)", code)

    body = {"outlet_id": s.outlet, "items": [{"variant_id": s.biryani_large, "qty": 1}], "codes": [code]}
    validated = (await app.client.post(VALIDATE, headers=h, json=body)).json()["data"]
    cart = (await get(app, h))["coupon"]
    if reason is None:
        assert cart["applicable"] is True and validated["valid"] is True
        assert cart["item_discount_paise"] == validated["item_discount_paise"] > 0
    else:
        rejected = validated["rejected"][0]
        assert (cart["applicable"], cart["reason"]) == (False, rejected["reason"]) == (False, reason)
        assert cart["detail"] == rejected["detail"]


@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
async def test_per_user_use_by_a_linked_deleted_account_counts_in_both(make_db_app: DbAppFactory, linked: bool) -> None:
    """A deleted account of the same identity already used the coupon: limit reached for the cart AND validate when
    linked; an unrelated deleted account's use counts for neither. Mutation-checked against the cart loader's CTE."""
    app = await make_db_app()
    s = await priced_shop(app)
    coupon_id = await insert_coupon(app.db, "ONCEPP", per_user_limit=1)
    h, cid = await customer(app, phone=A)
    (ghost,) = await insert_customers(app.db, 1)
    await sql(app.db, "UPDATE customers SET deleted_at = now(), phone = NULL WHERE id = $1", ghost)
    await sql(
        app.db,
        "INSERT INTO coupon_redemptions (id, coupon_id, customer_id, order_ref, idempotency_key, state,"
        " item_discount_paise, delivery_discount_paise, amount_paise, engine_version, rounding_strategy, expires_at,"
        " redeemed_at) VALUES (gen_random_uuid(), $1, $2, 'order-old', 'k-old', 'REDEEMED', 100, 0, 100, 'test',"
        " 'half_up', now(), now())",
        coupon_id,
        ghost,
    )
    if linked:
        await sql(app.db, "UPDATE customers SET linked_customer_ids = ARRAY[$1::uuid] WHERE id = $2", ghost, cid)
    await add(app, h, item(s.outlet, s.biryani_large))
    await sql(app.db, "UPDATE carts SET applied_coupon_id = $1", coupon_id)
    body = {"outlet_id": s.outlet, "items": [{"variant_id": s.biryani_large, "qty": 1}], "codes": ["ONCEPP"]}
    validated = (await app.client.post(VALIDATE, headers=h, json=body)).json()["data"]
    cart = (await get(app, h))["coupon"]
    if linked:
        assert (cart["applicable"], cart["reason"]) == (False, validated["rejected"][0]["reason"])
        assert cart["reason"] == "PER_USER_LIMIT"
    else:
        assert cart["applicable"] is True and validated["valid"] is True


async def test_combo_is_one_line_and_needs_its_components(db_app: DbApp) -> None:
    """Decision 6: a combo is ONE line with its own variant, price and tax slab (components are not split). It is
    unavailable when a component is not orderable at the outlet (the catalog's rule)."""
    s = await priced_shop(db_app)
    meal = await make_combo(db_app, s)

    h, _ = await customer(db_app, phone=A)
    await add_address(db_app, h)
    await add(db_app, h, item(s.outlet, meal))
    (line,) = (await get(db_app, h))["pricing"]["lines"]
    # 21900 x 500 / 10500 = 1042.86 -> 1043 (521 + 522): the combo's OWN price and slab, not 19900 + 5000
    assert (line["variant_id"], line["unit_price_paise"], line["tax"]["tax_paise"]) == (meal, 21900, 1043)
    assert (line["tax"]["cgst_paise"], line["tax"]["sgst_paise"]) == (521, 522)

    sold_out = await db_app.client.put(
        f"{ADMIN}/outlets/{s.outlet}/overrides/{s.cola}", headers=s.root, json={"is_available": False}
    )
    assert sold_out.status_code == 200, sold_out.text
    cart = await get(db_app, h)
    (line,) = cart["pricing"]["lines"]
    assert (line["available"], line["unavailable_reason"]) == (False, "COMBO_COMPONENT_UNAVAILABLE")
    assert cart["lines"][0]["reason"] == "COMBO_COMPONENT_UNAVAILABLE" and issues(cart) == ["UNAVAILABLE_ITEM"]


COMBO_BREAKS = {
    "outlet_override": "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, is_available, version)"
    " VALUES (gen_random_uuid(), $1, $2, false, 1)",
    "variant_inactive": "UPDATE product_variants SET is_active = false WHERE id = $2 AND $1::uuid IS NOT NULL",
    "unpublished": "UPDATE products SET status = 'DRAFT' WHERE id = (SELECT product_id FROM product_variants"
    " WHERE id = $2) AND $1::uuid IS NOT NULL",
    "deleted": "UPDATE products SET deleted_at = now() WHERE id = (SELECT product_id FROM product_variants"
    " WHERE id = $2) AND $1::uuid IS NOT NULL",
}


@pytest.mark.parametrize("brk", [None, *COMBO_BREAKS], ids=lambda b: b or "orderable")
async def test_combo_rule_is_the_same_on_every_path(db_app: DbApp, brk: str | None) -> None:
    """
    5b Part 0: ONE combo rule (catalog.availability) on the menu, at add time, in validate, in the cart's line view
    (coupon apply) and in the priced-cart loader (its own SQL). Each way a component can become unorderable is
    checked on all five paths.
    """
    s = await priced_shop(db_app)
    meal = await make_combo(db_app, s)
    combo_id = await db_val(db_app.db, "SELECT product_id FROM product_variants WHERE id = $1", uuid.UUID(meal))
    await insert_coupon(db_app.db, "TENOFF")
    h, _ = await customer(db_app, phone=A)
    await add_address(db_app, h)
    await add(db_app, h, item(s.outlet, meal))  # in the cart BEFORE the component breaks
    if brk is not None:
        await sql(db_app.db, COMBO_BREAKS[brk], uuid.UUID(s.outlet), uuid.UUID(s.cola))
    blocked = brk is not None

    # 1. menu (first read: nothing cached yet)
    detail = await db_app.client.get(f"/api/v1/customer/outlets/{s.outlet}/products/{combo_id}")
    assert detail.json()["data"]["is_available"] is (not blocked), detail.text
    # 2. add time (another customer)
    other, _ = await customer(db_app, phone=B)
    added = await db_app.client.post(f"{CART}/items", headers=other, json=item(s.outlet, meal))
    if blocked:
        assert added.status_code == 409 and "COMBO_COMPONENT_UNAVAILABLE" in added.text, added.text
    else:
        assert added.status_code == 200, added.text
    # 3. validate
    body = {"outlet_id": s.outlet, "items": [{"variant_id": meal, "qty": 1}], "codes": ["TENOFF"]}
    validated = await db_app.client.post(VALIDATE, headers=h, json=body)
    assert validated.status_code == (422 if blocked else 200), validated.text
    # 4. the line view (coupon apply needs an available line)
    applied = await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "TENOFF"})
    assert (applied.status_code, applied.json()["errors"][0]["code"] if blocked else None) == (
        (422, "CART_EMPTY") if blocked else (200, None)
    ), applied.text
    # 5. the priced cart (raw-SQL loader)
    (line,) = (await get(db_app, h))["pricing"]["lines"]
    assert (line["available"], line["unavailable_reason"]) == (
        (False, "COMBO_COMPONENT_UNAVAILABLE") if blocked else (True, None)
    )
