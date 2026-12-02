"""Cart rules on a real Postgres (5a-1: no prices): add / sum / caps, one outlet per cart (409 OUTLET_MISMATCH,
replace_cart), unavailable variants (refused at add, flagged on GET without failing it), optimistic PATCH, guest
tokens (header only; missing / invalid / merged), guest-cart creation limits per IP, merge rules + idempotency,
coupon apply with the SAME masking and throttle as validate, IDOR on address_id and across customers, no-store."""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest

from tests.conftest import DbApp, DbAppFactory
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
from tests.integration.coupon_support import CUSTOMER, customer, insert_coupon, shop, sql

pytestmark = pytest.mark.db
A, B = "+919876543201", "+919876543202"


async def _add(
    app: DbApp, h: dict[str, str], body: dict[str, Any], expect: int = 200, url: str = CART
) -> dict[str, Any]:
    resp = await app.client.post(f"{url}/items", headers=h, json=body)
    assert resp.status_code == expect, resp.text
    out: dict[str, Any] = resp.json()["data"] if expect == 200 else resp.json()["errors"][0]
    return out


async def _get(app: DbApp, h: dict[str, str], url: str = CART, **params: Any) -> dict[str, Any]:
    resp = await app.client.get(url, headers=h, params=params)
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


def _qty(cart: dict[str, Any]) -> dict[str, int]:
    return {line["variant_id"]: line["qty"] for line in cart["lines"]}


# ---------------------------------------------------------------------------------------------- add / caps / outlet
async def test_add_sums_caps_and_never_stores_prices(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app, phone=A)
    empty = await _get(db_app, h)
    assert empty["id"] is None and empty["lines"] == []  # no cart row until the first add
    await _add(db_app, h, item(s.outlet, s.cola, 15))
    cart = await _add(db_app, h, item(s.outlet, s.cola, 10))
    assert _qty(cart) == {s.cola: 20}  # 15 + 10 capped at CART_MAX_QTY_PER_LINE = 20
    assert cart["outlet_id"] == s.outlet and cart["priced"] is True  # 5a-2: priced on every read, never stored
    assert cart["pricing"]["lines"][0]["qty"] == 20
    for bad in (0, 21):
        assert (
            await db_app.client.post(f"{CART}/items", headers=h, json=item(s.outlet, s.cola, bad))
        ).status_code == 422
    columns = await db_val(
        db_app.db,
        "SELECT string_agg(column_name, ',') FROM information_schema.columns"
        " WHERE table_name IN ('carts', 'cart_items')",
    )
    assert "price" not in columns  # nothing about money is stored on a cart


async def test_one_outlet_per_cart_and_replace(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app, phone=A)
    await _add(db_app, h, item(s.outlet, s.cola, 2))
    err = await _add(db_app, h, item(s.other_outlet, s.cola, 1), expect=409)
    assert err["code"] == "OUTLET_MISMATCH"
    cart = await _add(db_app, h, item(s.other_outlet, s.biryani_small, 1, replace_cart=True))
    assert cart["outlet_id"] == s.other_outlet and _qty(cart) == {s.biryani_small: 1}
    removed = await db_app.client.delete(f"{CART}/items/{s.biryani_small}", headers=h)
    assert removed.json()["data"]["outlet_id"] is None  # empty again: free to pick any outlet
    assert (await _add(db_app, h, item(s.outlet, s.cola, 1)))["outlet_id"] == s.outlet


async def test_line_cap(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(CART_MAX_LINES=2)
    s = await shop(app)
    h, _ = await customer(app, phone=A)
    await _add(app, h, item(s.outlet, s.cola))
    await _add(app, h, item(s.outlet, s.biryani_small))
    assert (await _add(app, h, item(s.outlet, s.biryani_large), expect=422))["code"] == "CART_LIMIT_REACHED"
    assert _qty(await _add(app, h, item(s.outlet, s.cola, 3))) == {s.cola: 4, s.biryani_small: 1}  # existing line ok


async def test_unavailable_variants_refused_at_add_and_flagged_later(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app, phone=A)
    await sql(
        db_app.db,
        "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, is_available, version) "
        "VALUES (gen_random_uuid(), $1::uuid, $2::uuid, false, 1)",
        s.outlet,
        s.biryani_large,
    )
    err = await _add(db_app, h, item(s.outlet, s.biryani_large), expect=409)
    assert err["code"] == "PRODUCT_UNAVAILABLE"
    await _add(db_app, h, item(s.outlet, s.cola, 2))
    await _add(db_app, h, item(s.outlet, s.biryani_small, 1))
    # later: the biryani product is unpublished, the cola gets an unavailable override at this outlet
    await sql(db_app.db, "UPDATE products SET status = 'DRAFT' WHERE name = 'Chicken Biryani'")
    await sql(
        db_app.db,
        "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, is_available, version) "
        "VALUES (gen_random_uuid(), $1::uuid, $2::uuid, false, 1)",
        s.outlet,
        s.cola,
    )
    cart = await _get(db_app, h)  # GET never fails because of unavailable lines
    reasons = {line["variant_id"]: (line["available"], line["reason"]) for line in cart["lines"]}
    assert reasons == {s.cola: (False, "UNAVAILABLE_AT_OUTLET"), s.biryani_small: (False, "NOT_PUBLISHED")}
    assert cart["available_line_count"] == 0
    closed = str(await db_val(db_app.db, "SELECT id FROM outlets WHERE id <> $1::uuid LIMIT 1", s.outlet))
    await sql(db_app.db, "UPDATE outlets SET status = 'SUSPENDED' WHERE id = $1::uuid", closed)
    assert (await _add(db_app, h, item(closed, s.cola, 1, replace_cart=True), expect=404))["code"] == "NOT_FOUND"


async def test_patch_quantity_uses_the_cart_version(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app, phone=A)
    cart = await _add(db_app, h, item(s.outlet, s.cola, 1))
    version = cart["version"]
    ok = await db_app.client.patch(f"{CART}/items/{s.cola}", headers=h, json={"qty": 5, "version": version})
    assert ok.status_code == 200 and _qty(ok.json()["data"]) == {s.cola: 5}
    assert ok.json()["data"]["version"] == version + 1
    stale = await db_app.client.patch(f"{CART}/items/{s.cola}", headers=h, json={"qty": 7, "version": version})
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    missing = await db_app.client.patch(
        f"{CART}/items/{s.biryani_small}", headers=h, json={"qty": 1, "version": version + 1}
    )
    assert missing.status_code == 404


# ---------------------------------------------------------------------------------------------- isolation / IDOR
async def test_carts_are_per_customer_and_address_id_is_owner_checked(db_app: DbApp) -> None:
    s = await shop(db_app)
    await add_zone(db_app, s)
    ha, _ = await customer(db_app, phone=A)
    hb, _ = await customer(db_app, phone=B)
    await _add(db_app, ha, item(s.outlet, s.cola, 3))
    assert (await _get(db_app, hb))["lines"] == []  # B never sees A's cart (no cart id in any URL)
    a_inside = (await db_app.client.post(ADDRESSES, headers=ha, json=address_body(at=INSIDE))).json()["data"]["id"]
    a_outside = (await db_app.client.post(ADDRESSES, headers=ha, json=address_body("Far", at=OUTSIDE))).json()["data"][
        "id"
    ]
    assert (await _get(db_app, ha, address_id=a_inside))["address"] == {"id": a_inside, "serviceable": True}
    assert (await _get(db_app, ha, address_id=a_outside))["address"]["serviceable"] is False
    foreign = await db_app.client.get(CART, headers=hb, params={"address_id": a_inside})
    assert foreign.status_code == 404  # A's address id on B's cart
    assert foreign.headers["Cache-Control"] == "no-store"  # error responses too (middleware)


# ---------------------------------------------------------------------------------------------- guest carts
async def test_guest_token_rules(db_app: DbApp) -> None:
    s = await shop(db_app)
    created = await db_app.client.post(GUEST)
    assert created.status_code == 201
    token = created.json()["data"]["guest_token"]
    assert len(token) >= 43
    assert await db_val(db_app.db, "SELECT count(*) FROM carts WHERE guest_token_hash = $1", token) == 0  # hash only
    await _add(db_app, guest(token), item(s.outlet, s.cola, 2), url=GUEST)
    assert _qty(await _get(db_app, guest(token), url=GUEST)) == {s.cola: 2}
    missing = await db_app.client.get(GUEST)
    assert missing.status_code == 401
    in_query = await db_app.client.get(GUEST, params={"guest_token": token, "X-Guest-Cart": token})
    assert in_query.status_code == 401  # a token in the URL is ignored
    other = await new_guest_cart(db_app)
    assert (await db_app.client.get(GUEST, headers=guest("x" * 43))).status_code == 404  # unknown token
    assert (await db_app.client.get(GUEST, headers=guest("short"))).status_code == 404  # malformed
    assert _qty(await _get(db_app, guest(other), url=GUEST)) == {}  # another token = another, empty cart
    customer_h, _ = await customer(db_app, phone=A)
    assert (
        await db_app.client.get(GUEST, headers=customer_h)
    ).status_code == 401  # a bearer token is not a guest token


async def test_guest_cart_creation_is_limited_per_ip_per_minute(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(GUEST_CART_CREATE_PER_MINUTE=2)
    assert [(await app.client.post(GUEST)).status_code for _ in range(3)] == [201, 201, 429]


async def test_guest_cart_creation_has_a_daily_cap_per_ip(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(GUEST_CART_CREATE_PER_MINUTE=100, GUEST_CART_CREATE_PER_DAY=3)
    assert [(await app.client.post(GUEST)).status_code for _ in range(4)] == [201, 201, 201, 429]


# ---------------------------------------------------------------------------------------------- merge
async def _merge(app: DbApp, h: dict[str, str], token: str, expect: int = 200) -> dict[str, Any]:
    resp = await app.client.post(f"{CART}/merge", headers={**h, **guest(token)})
    assert resp.status_code == expect, resp.text
    data: dict[str, Any] = resp.json()["data"] if expect == 200 else {}
    return data


async def test_merge_adopts_sums_with_caps_and_kills_the_token(db_app: DbApp) -> None:
    s = await shop(db_app)
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.outlet, s.cola, 15), url=GUEST)
    h, _ = await customer(db_app, phone=A)
    first = await _merge(db_app, h, token)  # empty customer cart adopts the guest cart
    assert first["report"]["adopted"] is True and _qty(first["cart"]) == {s.cola: 15}
    assert (await db_app.client.get(GUEST, headers=guest(token))).status_code == 404  # the token is dead
    second_token = await new_guest_cart(db_app)
    await _add(db_app, guest(second_token), item(s.outlet, s.cola, 10), url=GUEST)
    await _add(db_app, guest(second_token), item(s.outlet, s.biryani_small, 1), url=GUEST)
    second = await _merge(db_app, h, second_token)
    assert _qty(second["cart"]) == {s.cola: 20, s.biryani_small: 1}  # 15 + 10 capped at 20
    assert (second["report"]["summed_lines"], second["report"]["capped_lines"], second["report"]["added_lines"]) == (
        1,
        1,
        1,
    )


async def test_merge_from_another_outlet_keeps_the_customer_cart(db_app: DbApp) -> None:
    s = await shop(db_app)
    h, _ = await customer(db_app, phone=A)
    await _add(db_app, h, item(s.outlet, s.cola, 1))
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.other_outlet, s.cola, 2), url=GUEST)
    await _add(db_app, guest(token), item(s.other_outlet, s.biryani_small, 2), url=GUEST)
    merged = await _merge(db_app, h, token)
    assert merged["report"]["skipped_outlet_mismatch"] == 2 and merged["report"]["adopted"] is False
    assert merged["cart"]["outlet_id"] == s.outlet and _qty(merged["cart"]) == {s.cola: 1}


async def test_merge_is_idempotent_for_the_same_customer_only(db_app: DbApp) -> None:
    s = await shop(db_app)
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.outlet, s.cola, 2), url=GUEST)
    ha, _ = await customer(db_app, phone=A)
    hb, _ = await customer(db_app, phone=B)
    first = await _merge(db_app, ha, token)
    again = await _merge(db_app, ha, token)
    assert again["report"] == first["report"] and _qty(again["cart"]) == {s.cola: 2}  # no double add
    await _merge(db_app, hb, token, expect=404)  # someone else replaying the token
    assert (await _get(db_app, hb))["lines"] == []


async def test_merge_never_adopts_a_coupon_from_the_guest_cart(db_app: DbApp) -> None:
    s = await shop(db_app)
    guest_coupon = await insert_coupon(db_app.db, "GUEST10")
    h, _ = await customer(db_app, phone=A)
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.outlet, s.cola, 1), url=GUEST)
    # guests cannot apply coupons; even a guest cart that somehow carries one does not pass it on
    await sql(db_app.db, "UPDATE carts SET applied_coupon_id = $1 WHERE customer_id IS NULL", guest_coupon)
    merged = await _merge(db_app, h, token)
    assert merged["report"]["coupon"] == "none" and merged["cart"]["coupon"] is None


async def test_merge_keeps_the_customers_coupon(db_app: DbApp) -> None:
    s = await shop(db_app)
    await insert_coupon(db_app.db, "MINE10")
    h, _ = await customer(db_app, phone=A)
    await _add(db_app, h, item(s.outlet, s.cola, 1))
    assert (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "MINE10"})).json()["data"]["applied"]
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.outlet, s.cola, 1), url=GUEST)
    merged = await _merge(db_app, h, token)
    assert merged["report"]["coupon"] == "kept_customer" and merged["cart"]["coupon"]["code"] == "MINE10"


# ---------------------------------------------------------------------------------------------- coupon on cart
async def test_apply_and_remove_a_coupon_stores_only_the_reference(db_app: DbApp) -> None:
    s = await shop(db_app)
    await insert_coupon(db_app.db, "TENOFF")
    h, cid = await customer(db_app, phone=A)
    empty = await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "TENOFF"})
    assert empty.status_code == 422 and empty.json()["errors"][0]["code"] == "CART_EMPTY"
    await _add(db_app, h, item(s.outlet, s.cola, 2))
    applied = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "tenoff"})).json()["data"]
    assert applied["applied"] is True and applied["coupon"] == {"code": "TENOFF"} and applied["rejection"] is None
    coupon = (await _get(db_app, h))["coupon"]  # 5a-2: re-evaluated against the priced cart on every read
    assert coupon["code"] == "TENOFF" and coupon["evaluated"] is True and coupon["applicable"] is True
    reserved = await db_val(db_app.db, "SELECT reserved_count FROM coupons WHERE code = 'TENOFF'")
    assert reserved == 0  # NO reservation (that is checkout, 5b)
    cleared = (await db_app.client.delete(f"{CART}/coupon", headers=h)).json()["data"]
    assert cleared["coupon"] is None
    assert await db_val(db_app.db, "SELECT applied_coupon_id FROM carts WHERE customer_id = $1", cid) is None


async def test_masked_reasons_are_identical_on_validate_and_on_the_cart(db_app: DbApp) -> None:
    s = await shop(db_app)
    await insert_coupon(db_app.db, "OFFNOW", status="INACTIVE")
    await insert_coupon(db_app.db, "TARGETED", targeted=True)  # no allowlist row for this customer
    await insert_coupon(db_app.db, "LATER")
    await sql(db_app.db, "UPDATE coupons SET valid_from = now() + interval '2 days' WHERE code = 'LATER'")
    h, _ = await customer(db_app, phone=A)
    await _add(db_app, h, item(s.outlet, s.cola, 2))
    seen: dict[str, set[str]] = {"cart": set(), "validate": set()}
    for code in ("NOSUCHCODE", "OFFNOW", "TARGETED", "LATER"):
        cart = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": code})).json()["data"]
        validate = await db_app.client.post(
            f"{CUSTOMER}/coupons/validate",
            headers=h,
            json={"outlet_id": s.outlet, "items": [{"variant_id": s.cola, "qty": 2}], "codes": [code]},
        )
        rejection = dict(cart["rejection"])
        assert cart["applied"] is False
        assert rejection == validate.json()["data"]["rejected"][0]  # the SAME masking function on both endpoints
        assert rejection["reason"] == "COUPON_INVALID" and rejection["detail"] == {}
        seen["cart"].add(str({k: v for k, v in rejection.items() if k != "code"}))
        seen["validate"].add(str({k: v for k, v in validate.json()["data"]["rejected"][0].items() if k != "code"}))
    assert len(seen["cart"]) == len(seen["validate"]) == 1  # unknown / inactive / targeted / not-yet: ONE answer


async def test_the_cart_shares_the_validate_failure_lockout(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(COUPON_VALIDATE_FAILURE_LIMIT=3)
    s = await shop(app)
    h, _ = await customer(app, phone=A)
    await _add(app, h, item(s.outlet, s.cola, 1))
    for i in range(3):  # 3 failures through the CART
        assert (await app.client.put(f"{CART}/coupon", headers=h, json={"code": f"GUESS{i:03d}"})).status_code == 200
    locked = await app.client.post(
        f"{CUSTOMER}/coupons/validate",
        headers=h,
        json={"outlet_id": s.outlet, "items": [{"variant_id": s.cola, "qty": 1}], "codes": ["GUESS999"]},
    )
    assert locked.status_code == 429 and locked.json()["errors"][0]["code"] == "COUPON_VALIDATION_LOCKED"
    still = await app.client.put(f"{CART}/coupon", headers=h, json={"code": "GUESS998"})
    assert still.status_code == 429  # and the cart is locked out too: not a second oracle


# ------------------------------------------------------------------------------ coupon rules (5a-1 amendments)
async def test_guests_get_a_fixed_login_required_with_no_lookup(db_app: DbApp) -> None:
    s = await shop(db_app)
    await insert_coupon(db_app.db, "REALCODE")
    token = await new_guest_cart(db_app)
    await _add(db_app, guest(token), item(s.outlet, s.cola, 1), url=GUEST)
    answers = []
    for url in (f"{CART}/coupon", f"{GUEST}/coupon"):
        for code in ("REALCODE", "NOSUCHCODE"):
            resp = await db_app.client.put(url, headers=guest(token), json={"code": code})
            answers.append((resp.status_code, resp.json()["errors"][0]["code"], resp.headers.get("X-DB-Query-Count")))
    assert set(answers) == {(401, "LOGIN_REQUIRED", "0")}  # identical for a real and an unknown code, 0 queries
    redis = fakeredis.aioredis.FakeRedis(server=db_app.redis_server)
    keys = [k async for k in redis.scan_iter(match="*cpnfail*")]
    await redis.aclose()
    assert keys == []  # no failure-throttle counter was touched


async def test_a_rejected_apply_keeps_the_attached_coupon_and_double_apply_is_idempotent(db_app: DbApp) -> None:
    s = await shop(db_app)
    await insert_coupon(db_app.db, "FIRSTCPN")
    await insert_coupon(db_app.db, "BIGSPEND", min_order_paise=10_000_000)
    await insert_coupon(db_app.db, "SECONDCPN")
    h, _ = await customer(db_app, phone=A)
    await _add(db_app, h, item(s.outlet, s.cola, 1))
    first = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "FIRSTCPN"})).json()["data"]
    again = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "FIRSTCPN"})).json()["data"]
    assert again["applied"] and again["version"] == first["version"]  # idempotent: nothing written
    rejected = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "BIGSPEND"})).json()["data"]
    assert rejected["applied"] is False and rejected["rejection"]["reason"] == "MIN_ORDER"
    assert rejected["rejection"]["detail"]["shortfall_paise"] > 0  # cart reasons are specific, with the shortfall
    assert (await _get(db_app, h))["coupon"]["code"] == "FIRSTCPN"  # the old coupon is untouched
    replaced = (await db_app.client.put(f"{CART}/coupon", headers=h, json={"code": "SECONDCPN"})).json()["data"]
    assert replaced["applied"] and replaced["version"] == first["version"] + 1
    assert (await _get(db_app, h))["coupon"]["code"] == "SECONDCPN"  # one coupon per cart: replaced


async def test_cart_reasons_do_not_count_towards_the_lockout(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(COUPON_VALIDATE_FAILURE_LIMIT=2)
    s = await shop(app)
    await insert_coupon(app.db, "BIGSPEND", min_order_paise=10_000_000)
    await insert_coupon(app.db, "GOODONE")
    h, _ = await customer(app, phone=A)
    await _add(app, h, item(s.outlet, s.cola, 1))
    for _ in range(4):  # 4 x MIN_ORDER: a customer editing a cart, not guessing codes
        resp = await app.client.put(f"{CART}/coupon", headers=h, json={"code": "BIGSPEND"})
        assert resp.status_code == 200 and resp.json()["data"]["rejection"]["reason"] == "MIN_ORDER"
    ok = await app.client.put(f"{CART}/coupon", headers=h, json={"code": "GOODONE"})
    assert ok.status_code == 200 and ok.json()["data"]["applied"] is True
