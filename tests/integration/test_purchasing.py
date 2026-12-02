"""
Phase 8b-1 purchasing on Postgres (ADR 0034), through the admin API:
  - suppliers (head office): create / edit / items / one preferred per item; outlet staff read but cannot change;
  - purchase orders: draft -> submit -> approve / reject, cancel, close; four eyes in the API AND the DB; stale
    versions, illegal moves, another outlet's order out of reach;
  - goods receipts: partial then full; each line one costed, dated batch + one GRN ledger row; the books and the
    valuation agree; the supplier's last price; GoodsReceived on the outbox; the Idempotency-Key replays (nothing
    twice) and refuses another body; FEFO needs a use-by date, expired goods and over-receipt refused;
  - StockLow re-armed by goods in; reorder suggestions (on order counted, packs rounded up);
  - goods receipts are append-only.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.inventory_support import adjust, books, call, outlet_inv, stock, stock_low_events
from tests.integration.kitchen_support import Staff
from tests.integration.purchasing_support import (
    SUPPLIERS,
    Buying,
    buying,
    key,
    line,
    pos,
    soon,
    supplier,
    supplies,
    valued,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def _events(app: DbApp, event_type: str) -> list[dict[str, Any]]:
    rows = await db_rows(app.db, "SELECT payload FROM outbox_events WHERE event_type = $1 ORDER BY seq", event_type)
    return [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"] for r in rows]


# ================================================================ suppliers
async def test_suppliers_are_head_office_and_one_preferred_per_item(papp: DbApp) -> None:
    b = await buying(papp)
    root = b.root
    sup = await call(
        papp,
        "POST",
        SUPPLIERS,
        root,
        201,
        code="freshfarm",
        name="Fresh Farm",
        gstin="29abcde1234f1z5",
        phone="+91 98450 00000",
        payment_terms_days=15,
    )
    assert (sup["code"], sup["gstin"], sup["payment_terms_days"]) == ("FRESHFARM", "29ABCDE1234F1Z5", 15)
    dup = await call(papp, "POST", SUPPLIERS, root, 409, code="FRESHFARM", name="Again")
    assert dup["code"] == "CONFLICT"
    bad = await call(papp, "POST", SUPPLIERS, root, 422, code="X2", name="Bad GSTIN", gstin="12345")
    assert bad["code"] == "VALIDATION_ERROR"
    # outlet staff read the list but never change it (supplier:manage must be held globally)
    assert any(s["code"] == "FRESHFARM" for s in await call(papp, "GET", SUPPLIERS, b.buyer.headers))
    denied = await call(papp, "POST", SUPPLIERS, b.buyer.headers, 403, code="MINE", name="Mine")
    assert denied["code"] == "PERMISSION_DENIED"
    # optimistic edit
    edited = await call(papp, "PATCH", f"{SUPPLIERS}/{sup['id']}", root, name="Fresh Farm Ltd", expected_version=1)
    assert edited["version"] == 2
    stale = await call(papp, "PATCH", f"{SUPPLIERS}/{sup['id']}", root, 409, name="Late", expected_version=1)
    assert stale["code"] == "STALE_VERSION"
    # items: naming a new preferred supplier un-prefers the old one
    await supplies(papp, root, b.supplier, b.chicken, 1000, price=24000, preferred=True)
    await supplies(papp, root, sup["id"], b.chicken, 2000, price=46000, preferred=True)
    preferred = await db_rows(
        papp.db, "SELECT supplier_id FROM supplier_items WHERE item_id = $1 AND is_preferred", uuid.UUID(b.chicken)
    )
    assert [str(r["supplier_id"]) for r in preferred] == [sup["id"]]
    detail = await call(papp, "GET", f"{SUPPLIERS}/{sup['id']}", b.buyer.headers)
    assert [(i["pack_size"], i["last_price_paise"], i["is_preferred"]) for i in detail["items"]] == [
        (2000, 46000, True)
    ]
    # the audit snapshot never carries contact details
    after = await db_val(
        papp.db,
        "SELECT after::text FROM audit_logs WHERE action = 'purchasing.supplier.create' AND entity_id = $1",
        sup["id"],
    )
    assert "98450" not in after and "contact" not in after


# ================================================================ lifecycle + four eyes
async def test_lifecycle_four_eyes_versions_and_scope(papp: DbApp) -> None:
    b = await buying(papp)
    po = await b.draft((b.chicken, 4, 1000, 25000), (b.rice, 2, 5000, 30000))
    assert (po["status"], po["total_paise"], po["number"][:3]) == ("DRAFT", 4 * 25000 + 2 * 30000, "PO-")
    assert {ln["code"][:4]: ln["qty_ordered"] for ln in po["lines"]} == {"CHIC": 4000, "RICE": 10000}
    # edit while DRAFT (all lines), then a stale version is refused
    po = await call(
        papp,
        "PATCH",
        pos(b.outlet, f"/{po['id']}"),
        b.buyer.headers,
        version=po["version"],
        note="Weekly order",
        lines=[{"item_id": b.chicken, "packs": 5, "pack_size": 1000, "price_per_pack_paise": 25000}],
    )
    assert (po["total_paise"], len(po["lines"]), po["note"]) == (125000, 1, "Weekly order")
    stale = await b.act({**po, "version": po["version"] - 1}, "submit", b.buyer, 409)
    assert stale["code"] == "STALE_VERSION"
    # cannot skip approval: an approver cannot approve a DRAFT
    skipped = await b.act(po, "approve", b.approver, 409)
    assert skipped["code"] == "INVALID_STATE_TRANSITION"
    po = await b.act(po, "submit", b.buyer)
    assert (po["status"], po["requested_by"]) == ("SUBMITTED", str(b.buyer.admin_id))
    # the inventory manager does not hold purchase:approve
    assert (await b.act(po, "approve", b.buyer, 403))["code"] == "PERMISSION_DENIED"
    # four eyes: head office raised AND submitted this one, and cannot approve it either
    own = await b.draft((b.rice, 1, 5000, 30000), who=_root(b))
    own = await b.act(own, "submit", _root(b))
    assert (await b.act(own, "approve", _root(b), 403))["code"] == "PURCHASE_SELF_APPROVAL"
    # ... nor can someone who only created it (another person submitted)
    mine = await b.draft((b.rice, 1, 5000, 30000), who=_root(b))
    mine = await b.act(mine, "submit", b.buyer)
    assert (await b.act(mine, "approve", _root(b), 403))["code"] == "PURCHASE_SELF_APPROVAL"
    # the outlet manager approves; reject needs a note
    po = await b.act(po, "approve", b.approver, note="OK for this week")
    assert (po["status"], po["decided_by"]) == ("APPROVED", str(b.approver.admin_id))
    assert (await b.act(own, "reject", b.approver, 422))["code"] == "VALIDATION_ERROR"  # no note
    own = await b.act(own, "reject", b.approver, note="Already ordered")
    assert own["status"] == "REJECTED"
    assert (await b.act(own, "cancel", b.buyer, 409, reason="too late"))["code"] == "INVALID_STATE_TRANSITION"
    # cancel before goods; close only after a part delivery
    assert (await b.act(po, "close", b.buyer, 409, reason="short"))["code"] == "INVALID_STATE_TRANSITION"
    cancelled = await b.act(mine, "cancel", b.buyer, reason="Supplier closed")
    assert (cancelled["status"], cancelled["closed_reason"]) == ("CANCELLED", "Supplier closed")
    # another outlet's path: 404 for head office, 403 for this outlet's staff
    other = pos(b.shop.other_outlet, f"/{po['id']}")
    assert (await call(papp, "GET", other, b.root, 404))["code"] == "NOT_FOUND"
    assert (await call(papp, "GET", other, b.buyer.headers, 403))["code"] == "PERMISSION_DENIED"
    listed = await call(papp, "GET", pos(b.outlet) + "?status=APPROVED", b.approver.headers)
    assert [p["id"] for p in listed] == [po["id"]]
    # the DB refuses a self-approval whatever the code does (CHECK four_eyes)
    with pytest.raises(asyncpg.CheckViolationError):
        await db_val(
            papp.db,
            "UPDATE purchase_orders SET decided_by = requested_by WHERE id = $1 RETURNING id",
            uuid.UUID(po["id"]),
        )
    actions = await db_rows(papp.db, "SELECT action FROM audit_logs WHERE entity_id = $1 ORDER BY created_at", po["id"])
    assert [a["action"] for a in actions] == [
        "purchasing.po.create",
        "purchasing.po.update",
        "purchasing.po.submit",
        "purchasing.po.approve",
    ]


def _root(b: Buying) -> Staff:
    """Head office (SUPER_ADMIN) as a Staff: only its headers are used."""
    return Staff(b.root, uuid.UUID(int=0))


# ================================================================ receiving
async def test_receipts_create_costed_batches_and_the_books_agree(papp: DbApp) -> None:
    b = await buying(papp)
    po = await b.approved((b.chicken, 10, 1000, 25000), (b.rice, 4, 5000, 30000))
    first, second = soon(5), soon(9)
    resp = await b.receive(
        po,
        line(po, b.chicken, 4, expires_on=second.isoformat(), supplier_batch_code="FF-1"),
        line(po, b.rice, 4, price_per_pack_paise=31000),  # dearer than ordered
        supplier_invoice_no="INV-77",
    )
    assert resp.status_code == 201, resp.text
    r1 = resp.json()["data"]
    assert (r1["total_paise"], r1["replayed"]) == (4 * 25000 + 4 * 31000, False)
    rice_line = next(ln for ln in r1["lines"] if ln["item_id"] == b.rice)
    assert (rice_line["qty"], rice_line["cost_paise"], rice_line["price_variance_paise"]) == (20000, 124000, 4000)
    po = await b.get(po["id"])
    assert (po["status"], po["received_paise"]) == ("PARTIALLY_RECEIVED", r1["total_paise"])
    # the rest of the chicken, with an EARLIER use-by date: FEFO lists it first
    resp = await b.receive(po, line(po, b.chicken, 6, expires_on=first.isoformat()))
    assert resp.status_code == 201, resp.text
    po = await b.get(po["id"])
    assert (po["status"], [ln["packs_outstanding"] for ln in po["lines"]]) == ("RECEIVED", [0, 0])
    assert po["received_paise"] == 10 * 25000 + 4 * 31000
    # stock, batches (cost + value), the books, the valuation
    assert await books(papp, b.outlet, b.chicken) == {"on_hand": 10000, "reserved": 0}
    assert await books(papp, b.outlet, b.rice) == {"on_hand": 20000, "reserved": 0}
    assert await valued(papp, b.outlet, b.chicken) == {"cost": 250000, "qty": 10000, "batches": 2}
    assert await valued(papp, b.outlet, b.rice) == {"cost": 124000, "qty": 20000, "batches": 1}
    detail = await stock(papp, b.buyer.headers, b.outlet, b.chicken)
    assert [(x["source"], x["expires_on"], x["cost_paise"], x["value_paise"]) for x in detail["batches"]] == [
        ("GRN", first.isoformat(), 150000, 150000),
        ("GRN", second.isoformat(), 100000, 100000),
    ]
    # use 2500 g (FEFO: from the 6 kg batch): what is left of it is worth 3500 / 6000 of its cost
    await adjust(papp, b.root, b.outlet, b.chicken, -2500)
    detail = await stock(papp, b.buyer.headers, b.outlet, b.chicken)
    assert [x["value_paise"] for x in detail["batches"]] == [87500, 100000]
    ledger = await call(papp, "GET", f"{outlet_inv(b.outlet)}/stock/{b.chicken}/ledger", b.buyer.headers)
    assert [x["kind"] for x in ledger] == ["ADJUST_OUT", "GRN", "GRN"]
    assert {x["reference_type"] for x in ledger if x["kind"] == "GRN"} == {"goods_receipt"}
    # the supplier's last price per pack, from the receipt
    price = await db_val(
        papp.db,
        "SELECT last_price_paise FROM supplier_items WHERE supplier_id = $1 AND item_id = $2",
        uuid.UUID(b.supplier),
        uuid.UUID(b.rice),
    )
    assert price == 31000
    # one GoodsReceived per receipt, keyed by the order
    events = await _events(papp, "GoodsReceived")
    assert [(e["status"], len(e["lines"])) for e in events] == [("PARTIALLY_RECEIVED", 2), ("RECEIVED", 1)]
    receipts = await call(papp, "GET", pos(b.outlet, f"/{po['id']}/receipts"), b.approver.headers)
    assert [r["supplier_invoice_no"] for r in receipts] == ["INV-77", None]
    # nothing more can come in
    late = await b.receive(po, line(po, b.rice, 1))
    assert late.status_code == 409 and late.json()["errors"][0]["code"] == "INVALID_STATE_TRANSITION"


async def test_receipt_refusals_and_the_idempotency_key(papp: DbApp) -> None:
    b = await buying(papp)
    draft = await b.draft((b.chicken, 2, 1000, 25000))
    po = await b.approved((b.chicken, 3, 1000, 25000), (b.rice, 1, 5000, 30000))

    async def refused(target: dict[str, Any], *lines: dict[str, Any], status: int, code: str, **kw: Any) -> None:
        resp = await b.receive(target, *lines, **kw)
        assert resp.status_code == status, resp.text
        assert resp.json()["errors"][0]["code"] == code

    await refused(
        draft, line(draft, b.chicken, 1, expires_on=soon().isoformat()), status=409, code="INVALID_STATE_TRANSITION"
    )
    await refused(po, line(po, b.chicken, 1), status=422, code="GRN_INVALID")  # FEFO without a use-by date
    yesterday = (date.today() - timedelta(days=2)).isoformat()
    await refused(po, line(po, b.chicken, 1, expires_on=yesterday), status=422, code="GRN_INVALID")
    await refused(po, line(po, b.chicken, 4, expires_on=soon().isoformat()), status=409, code="GRN_OVER_RECEIPT")
    await refused(po, {"po_line_id": str(uuid.uuid4()), "packs": 1}, status=422, code="GRN_INVALID")
    one = line(po, b.rice, 1)
    await refused(po, one, one, status=422, code="GRN_INVALID")  # the same line twice
    no_key = await papp.client.post(
        pos(b.outlet, f"/{po['id']}/receipts"), headers=b.buyer.headers, json={"lines": [one]}
    )
    assert no_key.status_code == 422
    assert await db_val(papp.db, "SELECT count(*) FROM goods_receipts") == 0  # nothing written by any refusal
    # the same key + the same body: the same receipt, nothing twice; another body: 409
    idem = key()
    body = [line(po, b.chicken, 2, expires_on=soon().isoformat())]
    first = await b.receive(po, *body, idem=idem)
    again = await b.receive(po, *body, idem=idem)
    assert first.status_code == again.status_code == 201, again.text
    assert again.json()["data"]["replayed"] is True
    assert again.json()["data"]["id"] == first.json()["data"]["id"]
    assert again.json()["data"]["lines"] == first.json()["data"]["lines"]
    other = await b.receive(po, line(po, b.chicken, 1, expires_on=soon().isoformat()), idem=idem)
    assert other.status_code == 409 and other.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await books(papp, b.outlet, b.chicken) == {"on_hand": 2000, "reserved": 0}
    assert await db_val(papp.db, "SELECT count(*) FROM goods_receipts") == 1
    assert len(await _events(papp, "GoodsReceived")) == 1
    audits = await db_val(papp.db, "SELECT count(*) FROM audit_logs WHERE action = 'purchasing.po.receive'")
    assert audits == 1  # a replay writes nothing, not even an audit row
    # close the short order: it stops counting as on order
    po = await b.get(po["id"])
    closed = await b.act(po, "close", b.buyer, reason="Rest not available")
    assert closed["status"] == "CLOSED"


# ================================================================ StockLow + suggestions
async def test_goods_in_rearm_stock_low_and_suggestions_count_what_is_on_order(papp: DbApp) -> None:
    b = await buying(papp)
    base = outlet_inv(b.outlet)
    await call(papp, "PUT", f"{base}/stock/{b.chicken}/reorder-level", b.root, reorder_level=5000)
    await call(papp, "PUT", f"{base}/stock/{b.rice}/reorder-level", b.root, reorder_level=10000)
    assert len(await stock_low_events(papp)) == 2  # both start below their level
    await supplies(papp, b.root, b.supplier, b.rice, 5000, price=30000, preferred=True)
    po = await b.approved((b.chicken, 6, 1000, 25000), (b.rice, 2, 5000, 30000))
    sugg = {s["item_id"]: s for s in await call(papp, "GET", f"{base}/reorder-suggestions", b.buyer.headers)}
    rice, chicken = sugg[b.rice], sugg[b.chicken]
    # rice: target 2 x 10000 - available 0 - on order 10000 = 10000 -> 2 packs of 5 kg from the preferred supplier
    assert (rice["on_order"], rice["need"], rice["packs"], rice["supplier"]["id"]) == (10000, 10000, 2, b.supplier)
    assert rice["last_price_paise"] == 30000
    # chicken: no preferred supplier -> the need, but no packs
    assert (chicken["on_order"], chicken["need"], chicken["packs"], chicken["supplier"]) == (6000, 4000, None, None)
    # goods in: chicken available 6000 >= 5000 -> re-armed (no longer suggested); a later drop alerts again
    resp = await b.receive(po, line(po, b.chicken, 6, expires_on=soon().isoformat()))
    assert resp.status_code == 201, resp.text
    low = await db_val(papp.db, "SELECT low_alerted FROM inventory_stock WHERE item_id = $1", uuid.UUID(b.chicken))
    assert low is False
    still_low = {s["item_id"] for s in await call(papp, "GET", f"{base}/reorder-suggestions", b.buyer.headers)}
    assert still_low == {b.rice}
    await adjust(papp, b.root, b.outlet, b.chicken, -2000)
    assert [e["item_id"] for e in await stock_low_events(papp)][-1] == b.chicken
    assert len(await stock_low_events(papp)) == 3


# ================================================================ append-only
async def test_goods_receipts_are_append_only(papp: DbApp) -> None:
    b = await buying(papp)
    po = await b.approved((b.rice, 2, 5000, 30000))
    resp = await b.receive(po, line(po, b.rice, 1))
    assert resp.status_code == 201, resp.text
    for sql in (
        "UPDATE goods_receipts SET total_paise = 0",
        "DELETE FROM goods_receipts",
        "UPDATE goods_receipt_lines SET cost_paise = 0",
        "DELETE FROM goods_receipt_lines",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await db_val(papp.db, sql)
    # an inactive supplier takes no new orders, but what it was already ordered can still be received
    await call(papp, "PATCH", f"{SUPPLIERS}/{b.supplier}", b.root, is_active=False)
    refused = await b.draft((b.rice, 1, 5000, 30000), expect=422)
    assert refused["code"] == "PURCHASE_ORDER_INVALID"
    rest = await b.receive(po, line(po, b.rice, 1))
    assert rest.status_code == 201, rest.text
    assert (await b.get(po["id"]))["status"] == "RECEIVED"
    # another supplier still can
    b.supplier = await supplier(papp, b.root)
    assert (await b.draft((b.rice, 1, 5000, 30000)))["status"] == "DRAFT"
