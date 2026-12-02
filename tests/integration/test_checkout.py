"""
Checkout on Postgres (5b-1): happy path (order snapshot, cart CHECKED_OUT, OrderPlaced in the outbox, order reads),
idempotent replay / reuse, refusals that write nothing (blocked, empty, price changed, payment method), coupon
reservation + COD redemption, saga failures that compensate, order history, IDOR, and the snapshot surviving
account deletion.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.uow import UnitOfWork
from app.modules.orders.service import OrderReadService
from tests.conftest import DbApp, DbAppFactory, make_settings
from tests.integration.auth_helpers import PASSWORD
from tests.integration.cart_support import CART, PROFILE, db_rows, db_val
from tests.integration.checkout_support import ORDERS, buyer, checkout, ready_shop, shown_hash
from tests.integration.coupon_support import insert_coupon, sql
from tests.integration.order_support import insert_order

pytestmark = pytest.mark.db
A, B = "+919876543201", "+919876543202"


async def counts(app: DbApp) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in ("orders", "order_items", "checkout_sagas", "idempotency_keys"):
        out[table] = int(await db_val(app.db, f"SELECT count(*) FROM {table}"))  # noqa: S608 - fixed names
    return out


async def test_cod_checkout_places_one_order_with_a_full_snapshot(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, A, (s.biryani_small, 2), (s.cola, 1))
    cart_before = (await db_app.client.get(CART, headers=b.headers)).json()["data"]
    resp = await checkout(db_app, b, "key-happy-0001", pricing_hash=cart_before["pricing"]["pricing_hash"])
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    assert data["state"] == "COMPLETED" and data["order"]["status"] == "PENDING"
    assert data["order"]["payable_paise"] == cart_before["pricing"]["payable_paise"]
    order_id = data["order"]["id"]

    detail = (await db_app.client.get(f"{ORDERS}/{order_id}", headers=b.headers)).json()["data"]
    pricing = cart_before["pricing"]
    assert [(i["variant_id"], i["qty"], i["total_paise"]) for i in detail["items"]] == [
        (ln["variant_id"], ln["qty"], ln["total_paise"]) for ln in pricing["lines"]
    ]
    assert (detail["cgst_paise"], detail["sgst_paise"], detail["igst_paise"]) == (
        pricing["cgst_paise"],
        pricing["sgst_paise"],
        pricing["igst_paise"],
    )
    assert detail["grand_total_paise"] == pricing["grand_total_paise"] and detail["payment_method"] == "COD"
    assert detail["customer_name"] == "Priya Sharma" and detail["address"]["line1"] == "Flat 4B, Lotus Residency"
    assert "lat" not in detail["address"] and detail["timeline"][0]["to_status"] == "PENDING"

    assert await db_val(db_app.db, "SELECT status FROM carts WHERE customer_id = $1", b.customer_id) == "CHECKED_OUT"
    new_cart = (await db_app.client.get(CART, headers=b.headers)).json()["data"]
    assert new_cart["id"] is None  # the next add starts a new cart
    events = await db_rows(db_app.db, "SELECT event_type, aggregate_id, payload FROM outbox_events")
    assert [(e["event_type"], e["aggregate_id"]) for e in events] == [("OrderPlaced", order_id)]
    payload = str(events[0]["payload"])
    assert "Priya" not in payload and "Lotus" not in payload  # no PII on the bus
    listed = (await db_app.client.get(ORDERS, headers=b.headers)).json()["data"]
    assert [o["id"] for o in listed["items"]] == [order_id] and listed["next_cursor"] is None


async def test_same_key_replays_and_a_different_body_is_refused(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, A, (s.biryani_small, 1))
    shown = await shown_hash(db_app, b)
    first = await checkout(db_app, b, "key-replay-0001", pricing_hash=shown)
    again = await checkout(db_app, b, "key-replay-0001", pricing_hash=shown)
    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()  # the SAME answer, byte for byte
    assert (await counts(db_app))["orders"] == 1
    other = await checkout(db_app, b, "key-replay-0001", pricing_hash="f" * 64)
    assert other.status_code == 409 and other.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"
    bad = await checkout(db_app, b, "short", pricing_hash=shown)
    assert bad.status_code == 422


@pytest.mark.parametrize(
    "case", ["no_address", "min_order", "empty", "price_changed", "online_without_gateway"], ids=lambda c: c
)
async def test_refusals_write_nothing(make_db_app: DbAppFactory, case: str) -> None:
    # ONLINE is refused only when no gateway is configured (PAYMENT_GATEWAY=disabled: prod until Phase 6)
    db_app = await make_db_app(**({"PAYMENT_GATEWAY": "disabled"} if case == "online_without_gateway" else {}))
    s = await ready_shop(db_app, min_order=30000 if case == "min_order" else 0)
    lines: tuple[tuple[str, int], ...] = () if case == "empty" else ((s.biryani_small, 1),)
    b = await buyer(db_app, s, A, *lines, address=case != "no_address")
    shown = await shown_hash(db_app, b)
    if case == "price_changed":
        await sql(
            db_app.db,
            "INSERT INTO outlet_variant_overrides (id, outlet_id, variant_id, price_paise, is_available, version)"
            " VALUES (gen_random_uuid(), $1, $2, 20900, true, 1)",
            uuid.UUID(s.outlet),
            uuid.UUID(s.biryani_small),
        )
    resp = await checkout(
        db_app,
        b,
        f"key-refuse-{case}",
        pricing_hash=shown,
        method="ONLINE" if case == "online_without_gateway" else "COD",
    )
    body: dict[str, Any] = resp.json()
    expected = {
        "no_address": (422, "CHECKOUT_BLOCKED"),
        "min_order": (422, "CHECKOUT_BLOCKED"),
        "empty": (422, "CART_EMPTY"),
        "price_changed": (409, "PRICE_CHANGED"),
        "online_without_gateway": (422, "PAYMENT_METHOD_UNAVAILABLE"),
    }[case]
    assert (resp.status_code, body["errors"][0]["code"]) == expected or (
        resp.status_code == expected[0] and body["message"]
    ), resp.text
    if case in ("no_address", "min_order"):
        assert [e["code"] for e in body["errors"]] == ["NO_ADDRESS" if case == "no_address" else "MIN_ORDER"]
        assert body["data"]["pricing"]["checkout_ready"] is False
    if case == "price_changed":
        new = body["data"]["pricing"]
        assert new["pricing_hash"] != shown and new["lines"][0]["unit_price_paise"] == 20900
        # nothing was written, so the SAME key may be used again with the new price
        retry = await checkout(db_app, b, f"key-refuse-{case}", pricing_hash=new["pricing_hash"])
        assert retry.status_code == 201, retry.text
        return
    assert await counts(db_app) == {"orders": 0, "order_items": 0, "checkout_sagas": 0, "idempotency_keys": 0}


async def test_coupon_is_reserved_then_redeemed_for_cod(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    coupon_id = await insert_coupon(db_app.db, "TENOFF")
    b = await buyer(db_app, s, A, (s.biryani_small, 1))
    applied = await db_app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": "TENOFF"})
    assert applied.json()["data"]["applied"] is True
    resp = await checkout(db_app, b, "key-coupon-0001")
    assert resp.status_code == 201, resp.text
    order_id = uuid.UUID(resp.json()["data"]["order"]["id"])
    row = (await db_rows(db_app.db, "SELECT coupon_code, item_discount_paise, coupon_redemption_id FROM orders"))[0]
    assert (row["coupon_code"], row["item_discount_paise"]) == ("TENOFF", 1990)  # 10 % of 19900
    red = (
        await db_rows(
            db_app.db,
            "SELECT state, order_ref, item_discount_paise FROM coupon_redemptions WHERE id = $1",
            row["coupon_redemption_id"],
        )
    )[0]
    assert red["state"] == "REDEEMED" and red["item_discount_paise"] == 1990
    counters = (
        await db_rows(db_app.db, "SELECT reserved_count, redeemed_count FROM coupons WHERE id = $1", coupon_id)
    )[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 1)
    assert order_id


async def test_coupon_exhausted_after_the_customer_looked_is_a_price_change(db_app: DbApp) -> None:
    """The coupon's last use went elsewhere AFTER the customer saw the discounted price: the server re-prices,
    the hash differs, PRICE_CHANGED with the new price (nothing written). The race INSIDE the saga (between the
    server's pricing and the reserve) is covered at service level (test_checkout_saga.py)."""
    s = await ready_shop(db_app)
    coupon_id = await insert_coupon(db_app.db, "ONLYONE", total_usage_limit=1)
    b = await buyer(db_app, s, A, (s.biryani_small, 1))
    assert (await db_app.client.put(f"{CART}/coupon", headers=b.headers, json={"code": "ONLYONE"})).json()["data"][
        "applied"
    ]
    shown = await shown_hash(db_app, b)
    await sql(db_app.db, "UPDATE coupons SET redeemed_count = 1 WHERE id = $1", coupon_id)  # someone else redeemed
    resp = await checkout(db_app, b, "key-lost-0001", pricing_hash=shown)
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "PRICE_CHANGED", resp.text
    assert resp.json()["data"]["pricing"]["item_discount_paise"] == 0
    assert (await counts(db_app))["checkout_sagas"] == 0


async def test_order_history_pages_and_other_customers_get_404(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, A, (s.cola, 1))
    other = await buyer(db_app, s, B, (s.cola, 1))
    ids = [await insert_order(db_app.db, b.customer_id, s.outlet, total=1000 * (i + 1)) for i in range(3)]
    first = (await db_app.client.get(ORDERS, headers=b.headers, params={"limit": 2})).json()["data"]
    assert [o["id"] for o in first["items"]] == [str(ids[2]), str(ids[1])]  # newest first
    second = (
        await db_app.client.get(ORDERS, headers=b.headers, params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()["data"]
    assert [o["id"] for o in second["items"]] == [str(ids[0])] and second["next_cursor"] is None
    assert (await db_app.client.get(f"{ORDERS}/{ids[0]}", headers=other.headers)).status_code == 404
    assert (await db_app.client.get(ORDERS, headers=other.headers)).json()["data"]["items"] == []
    bad = await db_app.client.get(ORDERS, headers=b.headers, params={"cursor": "nonsense"})
    assert bad.status_code == 422


async def test_order_snapshot_still_renders_after_the_customer_is_deleted(db_app: DbApp) -> None:
    """5a-1 carry-over: orders snapshot name + address; erasure scrubs the customer row, not the financial record."""
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, A, (s.biryani_small, 1))
    placed = await checkout(db_app, b, "key-erasure-0001")
    assert placed.status_code == 201, placed.text
    order_id = uuid.UUID(placed.json()["data"]["order"]["id"])
    await sql(db_app.db, "UPDATE orders SET status = 'DELIVERED' WHERE id = $1", order_id)  # closed: deletion allowed
    deleted = await db_app.client.request("DELETE", PROFILE, headers=b.headers, json={"password": PASSWORD})
    assert deleted.status_code == 200, deleted.text
    assert await db_val(db_app.db, "SELECT name FROM customers WHERE id = $1", b.customer_id) == "Deleted user"

    engine = create_async_engine(db_app.db.app_url)
    try:
        async with UnitOfWork(async_sessionmaker(engine, expire_on_commit=False)) as uow:
            detail = await OrderReadService(uow, make_settings()).detail(b.customer_id, order_id)
    finally:
        await engine.dispose()
    assert detail.customer_name == "Priya Sharma" and detail.address["line1"] == "Flat 4B, Lotus Residency"
    assert [i.name for i in detail.items] == ["Chicken Biryani"] and detail.grand_total_paise > 0
