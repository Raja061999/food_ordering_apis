"""
Order modify / cancel while PENDING (5c) on Postgres, through the API:
preview -> modify -> revisions -> cancel on COD and paid ONLINE orders; the price lock (untouched lines keep their sold
price, the recorded rounding rule, the delivery fee of the same zone, availability re-checked for every line); the
guards (status, stale version, window from pending_at, modification limit, pending payment, hash); the coupon in
post-redemption mode (deactivated / own use / no longer applies -> both breakdowns -> drop); the derived refund due
(never accumulated, ONLINE total increase refused); idempotency (replay, reuse across body / operation / order);
the stock port (one call with both sides; a failure rolls everything back); the verifier detecting corruption.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import build_session_factory
from app.modules.checkout import stock as stock_module
from app.modules.checkout.stock import StockLine, StockUnavailableError
from app.modules.coupons.repository import CouponRepository
from app.modules.orders.maintenance import verify_orders
from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import ADDRESSES, CART, OUTSIDE, address_body, db_rows, db_val
from tests.integration.checkout_support import ORDERS, buyer, checkout, ready_shop
from tests.integration.coupon_support import ADMIN, sql
from tests.integration.order_change_support import (
    Placed,
    as_uuid,
    body,
    cancel,
    detail,
    key,
    modify,
    place,
    preview,
)

pytestmark = pytest.mark.db
A, B = "+919876543201", "+919876543202"
FAR_RING = [[77.85, 13.15], [77.95, 13.15], [77.95, 13.25], [77.85, 13.25], [77.85, 13.15]]


def lines_of(d: dict[str, Any]) -> list[tuple[str, int, int]]:
    return [(i["variant_id"], i["qty"], i["unit_price_paise"]) for i in d["items"]]


def fee(pricing: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(f for f in pricing["fees"] if f["kind"] == kind)


async def verify(app: DbApp, *order_ids: str) -> list[tuple[str, str]]:
    engine = create_async_engine(app.db.admin_url)
    try:
        async with build_session_factory(engine)() as session:
            found = await verify_orders(session, [as_uuid(o) for o in order_ids])
    finally:
        await engine.dispose()
    return [(str(p.order_id), p.check) for p in found]


async def far_zone(app: DbApp, p: Placed, fee_paise: int = 7000) -> None:
    resp = await app.client.post(
        f"{ADMIN}/outlets/{p.shop.outlet}/zones",
        headers=p.shop.root,
        json={
            "name": "Far",
            "area": {"type": "Polygon", "coordinates": [FAR_RING]},
            "fee_paise": fee_paise,
            "min_order_paise": 0,
            "eta_minutes": 50,
        },
    )
    assert resp.status_code == 201, resp.text


async def second_address(app: DbApp, p: Placed, at: tuple[float, float] = OUTSIDE) -> str:
    resp = await app.client.post(ADDRESSES, headers=p.buyer.headers, json=address_body("Work", at=at))
    assert resp.status_code == 201, resp.text
    return str(resp.json()["data"]["id"])


async def place_basic(app: DbApp, phone: str = A, **kw: Any) -> Placed:
    shop = kw.pop("shop", None) or await ready_shop(app)
    return await place(app, phone, (shop.biryani_small, 1), shop=shop, **kw)


async def place_two_lines(app: DbApp, phone: str = A, **kw: Any) -> Placed:
    shop = await ready_shop(app)
    return await place(app, phone, (shop.biryani_small, 1), (shop.cola, 1), shop=shop, **kw)


# ---------------------------------------------------------------- the flow
async def test_cod_preview_modify_revisions_cancel(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    s = p.shop
    assert p.detail["status"] == "PENDING" and p.detail["version"] == 1 and p.detail["modifiable_until"] is not None
    assert p.detail["payable_paise"] == 24900 and p.detail["refund_due_paise"] == 0

    shown = await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 2)])
    assert shown.status_code == 200, shown.text
    view = shown.json()["data"]
    assert view["changes_nothing"] is False and view["blocking_issues"] == []
    assert (view["current_payable_paise"], view["new_payable_paise"]) == (24900, 34900)
    assert view["coupon"]["outcome"] == "NONE" and view["refund_due_paise"] == 0
    assert await db_val(db_app.db, "SELECT count(*) FROM order_revisions") == 0  # preview writes nothing

    done = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2)], pricing_hash=view["pricing_hash"])
    assert done.status_code == 200, done.text
    data = done.json()["data"]
    assert data["changed"] is True and data["revision_no"] == 1
    order = data["order"]
    assert order["version"] == 2 and order["modification_count"] == 1 and order["payable_paise"] == 34900
    assert [(i["variant_id"], i["qty"]) for i in order["items"]] == [(s.biryani_small, 1), (s.cola, 2)]
    assert [t["to_status"] for t in order["timeline"]] == ["PENDING"]  # RULE: no history row for a modify

    revisions = (await db_app.client.get(f"{ORDERS}/{p.order_id}/revisions", headers=p.buyer.headers)).json()["data"]
    assert [(r["revision_no"], r["order_version"], r["payable_paise"], r["lines"]) for r in revisions] == [
        (1, 1, 24900, 1)
    ]
    one = (await db_app.client.get(f"{ORDERS}/{p.order_id}/revisions/1", headers=p.buyer.headers)).json()["data"]
    assert [ln["qty"] for ln in one["before"]["lines"]] == [1] and len(one["after"]["lines"]) == 2
    assert [ln["variant_id"] for ln in one["diff"]["lines_added"]] == [s.cola]
    assert one["diff"]["totals"]["payable_paise"] == {"before": 24900, "after": 34900, "delta": 10000}
    assert one["diff"]["address_changed"] is False and "lat" not in one["before"]["address"]
    missing = await db_app.client.get(f"{ORDERS}/{p.order_id}/revisions/2", headers=p.buyer.headers)
    assert missing.status_code == 404

    events = await db_rows(
        db_app.db,
        "SELECT event_type, aggregate_version, payload FROM outbox_events WHERE aggregate_id = $1 ORDER BY seq",
        p.order_id,
    )
    assert [(e["event_type"], e["aggregate_version"]) for e in events] == [("OrderPlaced", 1), ("OrderModified", 2)]

    gone = await cancel(db_app, p)
    assert gone.status_code == 200, gone.text
    cancelled = gone.json()["data"]
    assert cancelled["status"] == "CANCELLED" and cancelled["cancel_reason"] == "CUSTOMER_CHANGED_MIND"
    assert cancelled["version"] == 3 and cancelled["modifiable_until"] is None and cancelled["refund_due_paise"] == 0
    assert [t["to_status"] for t in cancelled["timeline"]] == ["PENDING", "CANCELLED"]
    events = await db_rows(
        db_app.db,
        "SELECT event_type, aggregate_version FROM outbox_events WHERE aggregate_id = $1 ORDER BY seq",
        p.order_id,
    )
    assert [(e["event_type"], e["aggregate_version"]) for e in events][-1] == ("OrderCancelled", 3)
    again = await modify(db_app, p, [(s.biryani_small, 1)], pricing_hash="0" * 64, version=3)
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "ORDER_NOT_MODIFIABLE"
    assert await verify(db_app, p.order_id) == []


async def test_order_detail_shows_the_modify_deadline_from_pending_at(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    pending_at, placed_at = (
        await db_rows(db_app.db, "SELECT pending_at, placed_at FROM orders WHERE id = $1", as_uuid(p.order_id))
    )[0].values()
    assert pending_at >= placed_at
    until = p.detail["modifiable_until"]
    assert until is not None and until.startswith(str(pending_at.date()))


async def test_a_body_equal_to_the_order_changes_nothing(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    s = p.shop
    shown = (await preview(db_app, p, [(s.biryani_small, 1)])).json()["data"]
    assert shown["changes_nothing"] is True and shown["new_payable_paise"] == 24900
    resp = await modify(db_app, p, [(s.biryani_small, 1)])
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["changed"] is False and data["revision_no"] is None and data["order"]["version"] == 1
    assert await db_val(db_app.db, "SELECT count(*) FROM order_revisions") == 0
    assert await db_val(db_app.db, "SELECT count(*) FROM outbox_events WHERE event_type = 'OrderModified'") == 0


# ---------------------------------------------------------------- price lock (ADR 0024)
async def test_untouched_lines_keep_their_sold_price_changed_lines_pay_today(db_app: DbApp) -> None:
    p = await place_two_lines(db_app)
    s = p.shop
    await sql(
        db_app.db,
        "UPDATE product_variants SET price_paise = 25000, mrp_paise = 30000 WHERE id = $1",
        as_uuid(s.biryani_small),
    )
    await sql(
        db_app.db, "UPDATE product_variants SET price_paise = 6000, mrp_paise = 9000 WHERE id = $1", as_uuid(s.cola)
    )
    # biryani untouched (same qty), cola qty changed, large biryani new
    resp = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2), (s.biryani_large, 1)])
    assert resp.status_code == 200, resp.text
    order = resp.json()["data"]["order"]
    assert lines_of(order) == [(s.biryani_small, 1, 19900), (s.cola, 2, 6000), (s.biryani_large, 1, 34900)]


async def test_the_recorded_rounding_rule_is_reused_never_the_flag(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    await sql(db_app.db, "UPDATE orders SET rounding_strategy = 'half_even' WHERE id = $1", as_uuid(p.order_id))
    shown = (await preview(db_app, p, [(p.shop.biryani_small, 2)])).json()["data"]
    assert shown["pricing"]["rounding_strategy"] == "half_even"  # the flag (off: half_up) is not consulted


async def test_delivery_fee_stays_in_the_same_zone_and_is_repriced_in_another(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    s = p.shop
    await sql(db_app.db, "UPDATE delivery_zones SET fee_paise = 9000")  # the zone's fee changed after placement
    same = (await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 1)])).json()["data"]
    assert fee(same["pricing"], "DELIVERY")["gross_paise"] == 4000  # locked: still the placing zone
    await far_zone(db_app, p, 7000)
    work = await second_address(db_app, p)
    moved = await preview(db_app, p, [(s.biryani_small, 1)], address_id=work)
    assert moved.status_code == 200, moved.text
    assert fee(moved.json()["data"]["pricing"], "DELIVERY")["gross_paise"] == 7000  # another zone: today's fee
    resp = await modify(db_app, p, [(s.biryani_small, 1)], address_id=work)
    assert resp.status_code == 200, resp.text
    order = resp.json()["data"]["order"]
    assert order["address"]["label"] == "Work" and order["delivery_fee_paise"] == 7000
    point = await db_val(
        db_app.db, "SELECT ST_Y(delivery_location::geometry) FROM orders WHERE id = $1", as_uuid(p.order_id)
    )
    assert round(point, 2) == OUTSIDE[0]  # the point followed the address (copied in SQL)
    old_point = await db_val(db_app.db, "SELECT ST_Y(delivery_location::geometry) FROM order_revisions")
    assert round(old_point, 4) == 12.9719  # the revision kept the old point


async def test_an_unavailable_untouched_line_blocks_the_modify_flagged(db_app: DbApp) -> None:
    p = await place_two_lines(db_app)
    s = p.shop
    off = await db_app.client.put(
        f"{ADMIN}/outlets/{s.outlet}/overrides/{s.biryani_small}", headers=s.root, json={"is_available": False}
    )
    assert off.status_code == 200, off.text
    shown = (await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 2)])).json()["data"]
    assert [i["code"] for i in shown["blocking_issues"]] == ["UNAVAILABLE_ITEM"]
    assert shown["blocking_issues"][0]["detail"]["variant_ids"] == [s.biryani_small]
    resp = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2)], pricing_hash=shown["pricing_hash"])
    assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "UNAVAILABLE_ITEM"
    assert resp.json()["data"]["pricing"]["checkout_ready"] is False
    assert await db_val(db_app.db, "SELECT version FROM orders") == 1


# ---------------------------------------------------------------- guards
async def test_guards_stale_version_window_limit_hash_and_not_pending(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(ORDER_MAX_MODIFICATIONS=1)
    p = await place_basic(app)
    s = p.shop
    stale = await preview(app, p, [(s.biryani_small, 2)], version=7)
    assert stale.status_code == 409 and stale.json()["errors"][0]["code"] == "STALE_VERSION"
    wrong_hash = await modify(app, p, [(s.biryani_small, 2)], pricing_hash="f" * 64)
    assert wrong_hash.status_code == 409 and wrong_hash.json()["errors"][0]["code"] == "PRICE_CHANGED"
    assert wrong_hash.json()["data"]["pricing_hash"] != "f" * 64
    first = await modify(app, p, [(s.biryani_small, 2)])
    assert first.status_code == 200, first.text
    p.detail = first.json()["data"]["order"]
    assert p.detail["modifiable_until"] is None  # the limit is reached: no further modify
    limit = await preview(app, p, [(s.biryani_small, 3)])
    assert limit.status_code == 409 and limit.json()["errors"][0]["code"] == "ORDER_MODIFY_LIMIT_REACHED"

    q = await place_basic(app, B, shop=p.shop)
    await sql(
        app.db, "UPDATE orders SET pending_at = now() - interval '301 seconds' WHERE id = $1", as_uuid(q.order_id)
    )
    closed = await preview(app, q, [(q.shop.biryani_small, 2)])
    assert closed.status_code == 409 and closed.json()["errors"][0]["code"] == "ORDER_MODIFY_WINDOW_CLOSED"
    assert (await cancel(app, q)).status_code == 200  # RULE: cancel is not bound by the window


async def test_non_pending_order_is_not_modifiable_and_not_cancellable(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    await sql(db_app.db, "UPDATE orders SET status = 'CONFIRMED' WHERE id = $1", as_uuid(p.order_id))
    resp = await preview(db_app, p, [(p.shop.biryani_small, 2)])
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "ORDER_NOT_MODIFIABLE"
    gone = await cancel(db_app, p)
    assert gone.status_code == 409 and gone.json()["errors"][0]["code"] == "ORDER_NOT_CANCELLABLE"


async def test_an_order_whose_payment_is_pending_is_409_not_404(db_app: DbApp) -> None:
    s = await ready_shop(db_app)
    b = await buyer(db_app, s, A, (s.biryani_small, 1))
    resp = await checkout(db_app, b, key("online"), method="ONLINE")
    assert resp.status_code == 202, resp.text
    order_id = await db_val(db_app.db, "SELECT snapshot ->> 'order_id' FROM checkout_sagas")
    payload = body([(s.biryani_small, 2)], b.address_id, 1)
    shown = await db_app.client.post(f"{ORDERS}/{order_id}/modify-preview", headers=b.headers, json=payload)
    assert shown.status_code == 409 and shown.json()["errors"][0]["code"] == "ORDER_NOT_MODIFIABLE"
    gone = await db_app.client.post(
        f"{ORDERS}/{order_id}/cancel", headers={**b.headers, "Idempotency-Key": key()}, json={"reason": "OTHER"}
    )
    assert gone.status_code == 409 and gone.json()["errors"][0]["code"] == "ORDER_NOT_CANCELLABLE"
    unknown = await db_app.client.post(f"{ORDERS}/{uuid.uuid4()}/modify-preview", headers=b.headers, json=payload)
    assert unknown.status_code == 404


async def test_someone_elses_order_is_404_everywhere(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    other = await buyer(db_app, p.shop, B, (p.shop.cola, 1))
    intruder = Placed(p.shop, other, p.order_id, p.detail)
    assert (await preview(db_app, intruder, [(p.shop.biryani_small, 2)])).status_code == 404
    assert (await cancel(db_app, intruder)).status_code == 404
    assert (await db_app.client.get(f"{ORDERS}/{p.order_id}/revisions", headers=other.headers)).status_code == 404
    # an address that is not the caller's is "not found" too
    foreign = await db_app.client.post(
        f"{ORDERS}/{p.order_id}/modify-preview",
        headers=p.buyer.headers,
        json=body([(p.shop.biryani_small, 1)], other.address_id, 1),
    )
    assert foreign.status_code == 404


async def test_body_validation(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    s = p.shop
    dup = await preview(db_app, p, [(s.cola, 1), (s.cola, 2)])
    assert dup.status_code == 422
    unknown = await preview(db_app, p, [(str(uuid.uuid4()), 1)])
    assert unknown.status_code == 422
    empty = await preview(db_app, p, [])
    assert empty.status_code == 422
    priced = await db_app.client.post(
        f"{ORDERS}/{p.order_id}/modify-preview",
        headers=p.buyer.headers,
        json={**body([(s.cola, 1)], p.address_id, 1), "unit_price_paise": 1},
    )
    assert priced.status_code == 422  # a request can never carry a price
    no_key = await db_app.client.post(
        f"{ORDERS}/{p.order_id}/cancel", headers=p.buyer.headers, json={"reason": "OTHER"}
    )
    assert no_key.status_code == 422
    bad_reason = await db_app.client.post(
        f"{ORDERS}/{p.order_id}/cancel",
        headers={**p.buyer.headers, "Idempotency-Key": key()},
        json={"reason": "SUSPECTED_FRAUD_BY_ME"},
    )
    assert bad_reason.status_code == 422


# ---------------------------------------------------------------- coupon: post-redemption mode
async def test_coupon_deactivated_after_placement_survives_and_is_adjusted_in_place(db_app: DbApp) -> None:
    p = await place_two_lines(db_app, coupon="TENOFF", coupon_fields={"per_user_limit": 1, "total_usage_limit": 1})
    s = p.shop
    assert p.detail["item_discount_paise"] == 2490  # 10 % of 24900
    coupon_id = await db_val(db_app.db, "SELECT id FROM coupons WHERE code = 'TENOFF'")
    # deactivated and past its end since placement; its only use (total AND per user) is THIS order's
    await sql(
        db_app.db,
        "UPDATE coupons SET status = 'INACTIVE', valid_to = now() - interval '1 minute' WHERE id = $1",
        coupon_id,
    )
    shown = (await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 2)])).json()["data"]
    assert shown["coupon"] == {"code": "TENOFF", "outcome": "ADJUSTED", "before_paise": 2490, "after_paise": 2990}
    resp = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2)], pricing_hash=shown["pricing_hash"])
    assert resp.status_code == 200, resp.text
    use = (await db_rows(db_app.db, "SELECT state, item_discount_paise, amount_paise FROM coupon_redemptions"))[0]
    assert (use["state"], use["item_discount_paise"], use["amount_paise"]) == ("REDEEMED", 2990, 2990)
    counters = (await db_rows(db_app.db, "SELECT reserved_count, redeemed_count FROM coupons"))[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 1)  # same ONE use: not double counted
    assert await db_val(db_app.db, "SELECT coupon_item_discount_paise FROM order_revisions") == 2490
    assert await verify(db_app, p.order_id) == []


async def test_coupon_that_no_longer_applies_returns_both_prices_then_drops(db_app: DbApp) -> None:
    p = await place_two_lines(db_app, coupon="BIG", coupon_fields={"min_order_paise": 24000})
    s = p.shop
    shown = (await preview(db_app, p, [(s.cola, 1)])).json()["data"]
    assert shown["coupon"]["outcome"] == "NO_LONGER_APPLIES"
    assert [i["code"] for i in shown["blocking_issues"]] == ["COUPON_NO_LONGER_APPLIES"]
    alt = shown["without_coupon"]
    resp = await modify(db_app, p, [(s.cola, 1)], pricing_hash=shown["pricing_hash"])
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "COUPON_NO_LONGER_APPLIES"
    both = resp.json()["data"]
    assert both["current"]["payable_paise"] == p.detail["payable_paise"]
    assert both["after_dropping_coupon"]["pricing_hash"] == alt["pricing_hash"]
    assert both["after_dropping_coupon"]["payable_paise"] == 5000 + 1000 + 4000
    assert await db_val(db_app.db, "SELECT state FROM coupon_redemptions") == "REDEEMED"  # nothing written

    dropped = await modify(db_app, p, [(s.cola, 1)], pricing_hash=alt["pricing_hash"], drop_coupon=True)
    assert dropped.status_code == 200, dropped.text
    order = dropped.json()["data"]["order"]
    assert order["coupon_code"] is None and order["item_discount_paise"] == 0 and order["payable_paise"] == 10000
    use = (await db_rows(db_app.db, "SELECT state, release_reason FROM coupon_redemptions"))[0]
    assert (use["state"], use["release_reason"]) == ("RELEASED", "COUPON_DROPPED")  # REDEEMED -> RELEASED
    counters = (await db_rows(db_app.db, "SELECT reserved_count, redeemed_count FROM coupons"))[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 0)
    assert await verify(db_app, p.order_id) == []
    drift = await coupon_drift(db_app)
    assert drift == []


async def coupon_drift(app: DbApp) -> list[Any]:
    engine = create_async_engine(app.db.admin_url)
    try:
        async with build_session_factory(engine)() as session:
            return list(await CouponRepository(session).counter_drift())
    finally:
        await engine.dispose()


async def test_cancel_releases_the_redeemed_coupon_and_writes_history(db_app: DbApp) -> None:
    p = await place_basic(db_app, coupon="TENOFF")
    resp = await cancel(db_app, p, reason="ORDERED_BY_MISTAKE")
    assert resp.status_code == 200, resp.text
    use = (await db_rows(db_app.db, "SELECT state, release_reason FROM coupon_redemptions"))[0]
    assert (use["state"], use["release_reason"]) == ("RELEASED", "ORDER_CANCELLED")
    counters = (await db_rows(db_app.db, "SELECT reserved_count, redeemed_count FROM coupons"))[0]
    assert (counters["reserved_count"], counters["redeemed_count"]) == (0, 0)
    log = await db_rows(
        db_app.db, "SELECT from_status, to_status, actor_type, reason FROM order_status_log ORDER BY created_at"
    )
    assert [(r["from_status"], r["to_status"], r["actor_type"], r["reason"]) for r in log][-1] == (
        "PENDING",
        "CANCELLED",
        "CUSTOMER",
        "ORDERED_BY_MISTAKE",
    )
    assert await coupon_drift(db_app) == [] and await verify(db_app, p.order_id) == []


# ---------------------------------------------------------------- paid ONLINE orders: derived refund due
async def test_paid_online_order_refund_due_is_derived_and_total_cannot_rise(db_app: DbApp) -> None:
    p = await place_two_lines(db_app, method="ONLINE")
    s = p.shop
    paid = p.detail["payable_paise"]
    assert (p.detail["payment_status"], p.detail["captured_paise"], paid) == ("CAPTURED", 29900, 29900)

    down = await modify(db_app, p, [(s.biryani_small, 1)])  # -5000
    assert down.status_code == 200, down.text
    p.detail = down.json()["data"]["order"]
    assert (p.detail["payable_paise"], p.detail["refund_due_paise"]) == (24900, 5000)
    lower = await modify(db_app, p, [(s.cola, 1)])  # payable 10000
    assert lower.status_code == 200, lower.text
    p.detail = lower.json()["data"]["order"]
    assert p.detail["refund_due_paise"] == 19900  # derived (29900 - 10000), NOT 5000 + 14900 accumulated
    back = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 1)])  # back up to exactly what was paid
    assert back.status_code == 200, back.text
    p.detail = back.json()["data"]["order"]
    assert p.detail["refund_due_paise"] == 0
    shown = (await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 2)])).json()["data"]
    assert [i["code"] for i in shown["blocking_issues"]] == ["ORDER_TOTAL_INCREASE"]
    up = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2)], pricing_hash=shown["pricing_hash"])
    assert up.status_code == 409 and up.json()["errors"][0]["code"] == "ORDER_TOTAL_INCREASE"
    assert "cancel" in up.json()["message"].lower()
    assert up.json()["data"]["paid_paise"] == 29900 and up.json()["data"]["new_payable_paise"] == 34900
    assert await verify(db_app, p.order_id) == []

    gone = await cancel(db_app, p)
    assert gone.status_code == 200, gone.text
    assert gone.json()["data"]["refund_due_paise"] == 29900  # everything paid comes back
    payload = json.loads(
        await db_val(db_app.db, "SELECT payload FROM outbox_events WHERE event_type = 'OrderCancelled'")
    )
    assert payload["refund_due_paise"] == 29900 and payload["reason"] == "CUSTOMER_CHANGED_MIND"
    due = await db_val(db_app.db, "SELECT count(*) FROM orders WHERE refund_due_paise > 0")
    assert due == 1 and await verify(db_app, p.order_id) == []


async def test_refunds_already_issued_are_subtracted(db_app: DbApp) -> None:
    p = await place_two_lines(db_app, method="ONLINE")
    s = p.shop
    first = await modify(db_app, p, [(s.biryani_small, 1)])
    p.detail = first.json()["data"]["order"]
    # Phase 6 refunded the 5000 owed
    await sql(
        db_app.db,
        "UPDATE orders SET refunds_issued_paise = 5000, refund_due_paise = 0 WHERE id = $1",
        as_uuid(p.order_id),
    )
    p.detail = await detail(db_app, p.buyer, p.order_id)
    up = await preview(db_app, p, [(s.biryani_small, 1), (s.cola, 1)])  # back to 29900: above what is still held
    assert [i["code"] for i in up.json()["data"]["blocking_issues"]] == ["ORDER_TOTAL_INCREASE"]
    down = await modify(db_app, p, [(s.cola, 1)])
    assert down.status_code == 200, down.text
    assert down.json()["data"]["order"]["refund_due_paise"] == 29900 - 10000 - 5000
    gone = await cancel(db_app, p)
    assert gone.json()["data"]["refund_due_paise"] == 29900 - 5000


# ---------------------------------------------------------------- idempotency (G6)
async def test_same_key_replays_and_reuse_across_body_operation_or_order_is_refused(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    s = p.shop
    k = key("same")
    first = await modify(db_app, p, [(s.biryani_small, 2)], idem=k)
    assert first.status_code == 200, first.text
    # replay: the SAME body (version 1 and the hash it carried) -> the SAME answer, nothing applied twice
    sent = first.request.content
    again = await db_app.client.post(
        f"{ORDERS}/{p.order_id}/modify",
        headers={**p.buyer.headers, "Idempotency-Key": k, "Content-Type": "application/json"},
        content=sent,
    )
    assert (again.status_code, again.json()) == (200, first.json())
    assert await db_val(db_app.db, "SELECT count(*) FROM order_revisions") == 1
    other_body = await modify(db_app, p, [(s.biryani_small, 3)], idem=k, pricing_hash="a" * 64, version=2)
    assert other_body.status_code == 409 and other_body.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"
    other_op = await cancel(db_app, p, idem=k)
    assert other_op.status_code == 409 and other_op.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"
    q = await place_basic(db_app, B, shop=s)
    cancel_twice = await cancel(db_app, q, idem=key("c"))
    assert cancel_twice.status_code == 200
    same_cancel = await db_app.client.post(
        f"{ORDERS}/{q.order_id}/cancel",
        headers={**q.buyer.headers, "Idempotency-Key": cancel_twice.request.headers["Idempotency-Key"]},
        json={"reason": "CUSTOMER_CHANGED_MIND"},
    )
    assert (same_cancel.status_code, same_cancel.json()) == (200, cancel_twice.json())
    new_key = await cancel(db_app, q)
    assert new_key.status_code == 409 and new_key.json()["errors"][0]["code"] == "ORDER_NOT_CANCELLABLE"


async def test_a_key_reused_on_another_order_of_the_same_customer_is_refused(db_app: DbApp) -> None:
    p = await place_basic(db_app)
    k = key("cross")
    assert (await cancel(db_app, p, idem=k)).status_code == 200
    # the same customer places a second order
    s = p.shop
    added = await db_app.client.post(
        f"{CART}/items", headers=p.buyer.headers, json={"outlet_id": s.outlet, "variant_id": s.cola, "qty": 1}
    )
    assert added.status_code == 200, added.text
    resp = await checkout(db_app, p.buyer, key("checkout"))
    assert resp.status_code == 201, resp.text
    second = Placed(s, p.buyer, resp.json()["data"]["order"]["id"], {})
    second.detail = await detail(db_app, p.buyer, second.order_id)
    reused = await cancel(db_app, second, idem=k)
    assert reused.status_code == 409 and reused.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"


# ---------------------------------------------------------------- stock port (G5)
class RecordingStock:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[str, list[StockLine], list[StockLine]]] = []
        self.fail = fail

    async def reserve(self, session: Any, key: str, outlet_id: uuid.UUID, lines: Any) -> str:
        return f"rec:{key}"

    async def release(self, session: Any, hold_id: str) -> None:
        return None

    async def replace(self, session: Any, order_id: uuid.UUID, old: Any, new: Any) -> None:
        self.calls.append((str(order_id), list(old), list(new)))
        if self.fail:
            raise StockUnavailableError("no more cola")

    async def replace_shortage(self, session: Any, order_id: uuid.UUID, new: Any) -> list[uuid.UUID]:
        return []


async def test_stock_port_gets_both_sides_once_and_a_failure_rolls_back_everything(
    db_app: DbApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = await place_basic(db_app, coupon="TENOFF")
    s = p.shop
    recorder = RecordingStock()
    monkeypatch.setattr("app.modules.orders.changes.stock_port", lambda: recorder)
    ok_resp = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 2)])
    assert ok_resp.status_code == 200, ok_resp.text
    small, cola = as_uuid(s.biryani_small), as_uuid(s.cola)
    assert recorder.calls == [(p.order_id, [StockLine(small, 1)], [StockLine(small, 1), StockLine(cola, 2)])]
    assert stock_module.stock_delta([StockLine(small, 1)], [StockLine(small, 1), StockLine(cola, 2)]) == [
        StockLine(cola, 2)
    ]
    p.detail = ok_resp.json()["data"]["order"]
    before = await snapshot_rows(db_app)

    failing = RecordingStock(fail=True)
    monkeypatch.setattr("app.modules.orders.changes.stock_port", lambda: failing)
    resp = await modify(db_app, p, [(s.biryani_small, 1), (s.cola, 3)])
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "OUT_OF_STOCK"
    assert len(failing.calls) == 1 and await snapshot_rows(db_app) == before  # all-or-nothing
    gone = await cancel(db_app, p)
    assert gone.status_code == 409 and gone.json()["errors"][0]["code"] == "OUT_OF_STOCK"
    assert failing.calls[-1][2] == [] and await snapshot_rows(db_app) == before


async def snapshot_rows(app: DbApp) -> dict[str, Any]:
    return {
        "order": [
            tuple(r)
            for r in await db_rows(
                app.db, "SELECT status, version, payable_paise, item_discount_paise, modification_count FROM orders"
            )
        ],
        "items": [
            tuple(r) for r in await db_rows(app.db, "SELECT line_no, variant_id, qty FROM order_items ORDER BY 1")
        ],
        "revisions": await db_val(app.db, "SELECT count(*) FROM order_revisions"),
        "use": [tuple(r) for r in await db_rows(app.db, "SELECT state, amount_paise FROM coupon_redemptions")],
        "events": await db_val(app.db, "SELECT count(*) FROM outbox_events"),
        "keys": await db_val(app.db, "SELECT count(*) FROM idempotency_keys WHERE scope = 'order'"),
    }


# ---------------------------------------------------------------- the verifier (G8)
async def test_verifier_detects_each_injected_corruption(db_app: DbApp) -> None:
    p = await place_two_lines(db_app, coupon="TENOFF", method="ONLINE")
    s = p.shop
    resp = await modify(db_app, p, [(s.biryani_small, 1)])
    assert resp.status_code == 200, resp.text
    oid = as_uuid(p.order_id)
    assert await verify(db_app, p.order_id) == []
    cases = {
        "ITEMS_SUBTOTAL": (
            "UPDATE orders SET items_subtotal_paise = items_subtotal_paise + 1 WHERE id = $1",
            "UPDATE orders SET items_subtotal_paise = items_subtotal_paise - 1 WHERE id = $1",
        ),
        "REDEMPTION_AMOUNT": (
            "UPDATE coupon_redemptions SET item_discount_paise = item_discount_paise + 1,"
            " amount_paise = amount_paise + 1",
            "UPDATE coupon_redemptions SET"
            " item_discount_paise = item_discount_paise - 1, amount_paise = amount_paise - 1",
        ),
        "REFUND_DUE": (
            "UPDATE orders SET refund_due_paise = refund_due_paise + 1 WHERE id = $1",
            "UPDATE orders SET refund_due_paise = refund_due_paise - 1 WHERE id = $1",
        ),
        "REVISIONS": (
            "UPDATE orders SET modification_count = 2 WHERE id = $1",
            "UPDATE orders SET modification_count = 1 WHERE id = $1",
        ),
        "GRAND_TOTAL": (
            "UPDATE order_items SET total_paise = total_paise + 1 WHERE order_id = $1",
            "UPDATE order_items SET total_paise = total_paise - 1 WHERE order_id = $1",
        ),
    }
    for check, (corrupt, repair) in cases.items():
        await sql(db_app.db, corrupt, *([oid] if "$1" in corrupt else []))
        assert (p.order_id, check) in await verify(db_app, p.order_id), check
        await sql(db_app.db, repair, *([oid] if "$1" in repair else []))
        assert await verify(db_app, p.order_id) == [], check


async def test_preview_is_rate_limited_on_its_own_budget(make_db_app: DbAppFactory) -> None:
    app = await make_db_app(RATE_LIMIT_PREVIEW=2)
    p = await place_basic(app)
    codes = [(await preview(app, p, [(p.shop.biryani_small, 2)])).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert (await detail(app, p.buyer, p.order_id))["status"] == "PENDING"  # other routes keep their budget
