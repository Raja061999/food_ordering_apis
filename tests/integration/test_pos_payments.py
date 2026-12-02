"""
POS payments, invoices and shift close (7c-2) on Postgres, through the API: split payment (card + cash with change),
idempotent taps, cash / card rules, UPI pending -> check / cancel on the mock gateway, wallet with the customer's code
(bound to bill + amount), no void after payment, the GST invoice (gap-free number, lines that add up, immutable),
shift close (blocked while bills are open / unpaid, variance reason, frozen Z-report, X-report while open), a
manager closing another cashier's drawer, and an online order invoiced by the `invoicing` consumer at DELIVERED.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from app.messaging.base_consumer import Outcome
from app.modules.invoices.numbering import fy_label, fy_short, fy_start_year
from app.modules.invoices.service import issue_if_delivered
from tests.conftest import DbApp, DbAppFactory
from tests.integration.auth_helpers import otp_from_mailbox
from tests.integration.cart_support import db_rows, db_val
from tests.integration.coupon_support import customer
from tests.integration.kitchen_support import Staff, accepted_with_kots
from tests.integration.payment_support import pay as gateway_pay
from tests.integration.pos_support import (
    Pos,
    deliver_to,
    invoicing_consumer,
    key,
    order_status_events,
    pos,
)

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, OTP_RESEND_COOLDOWN_S=0)


def fy_now() -> tuple[str, str]:
    start = fy_start_year(datetime.now(UTC), "Asia/Kolkata")
    return fy_label(start), fy_short(start)


async def series(p: Pos) -> str:
    return str(await db_val(p.app.db, "SELECT invoice_series FROM outlets WHERE id = $1", uuid.UUID(p.k.outlet)))


async def invoice(p: Pos, invoice_id: str, who: Any = None) -> dict[str, Any]:
    resp = await p.app.client.get(
        f"/api/v1/admin/outlets/{p.k.outlet}/invoices/{invoice_id}", headers=(who or p.k.manager).headers
    )
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


async def test_split_payment_card_then_cash_with_change_issues_the_invoice(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    await p.shift(cashier)
    open_bill = await p.bill(cashier)
    open_bill = await p.add(open_bill, cashier, s.cola, 1)
    early = await p.pay(open_bill, cashier, "CASH", 409)
    assert early["code"] == "POS_BILL_NOT_PAYABLE"  # send first
    bill = await p.sent(cashier, (s.biryani_small, 2), (s.cola, 1))
    owed = await p.payments(bill, cashier)
    total = owed["grand_total_paise"]
    assert (owed["due_paise"], owed["captured_paise"], owed["payments"]) == (total, 0, [])

    card_key = key()
    after_card = await p.pay(bill, cashier, "CARD", amount_paise=20_000, reference="APR-482913", client_key=card_key)
    assert (after_card["bill_status"], after_card["due_paise"]) == ("SENT", total - 20_000)
    again = await p.pay(bill, cashier, "CARD", amount_paise=20_000, reference="APR-482913", client_key=card_key)
    assert [x["id"] for x in again["payments"]] == [x["id"] for x in after_card["payments"]]  # a double tap
    reused = await p.pay(bill, cashier, "CASH", 409, amount_paise=100, client_key=card_key)
    assert reused["code"] == "IDEMPOTENCY_KEY_REUSED"

    tendered = total - 20_000 + 5_000
    paid = await p.pay(bill, cashier, "CASH", tendered_paise=tendered)  # amount omitted = everything due
    assert (paid["bill_status"], paid["due_paise"], paid["change_paise"]) == ("PAID", 0, 5_000)
    assert paid["payment_method"] == "SPLIT"
    cash = next(x for x in paid["payments"] if x["method"] == "CASH")
    assert (cash["amount_paise"], cash["tendered_paise"], cash["change_paise"]) == (total - 20_000, tendered, 5_000)
    fy, short = fy_now()
    assert paid["invoice_number"] == f"{await series(p)}/{short}/000001"
    drawer = await p.call("GET", "/shifts/current", cashier)
    assert drawer["cash_sales_paise"] == total - 20_000  # the amount kept, not the tendered note (change went back)

    order = (
        await db_rows(
            papp.db,
            "SELECT payment_status, payment_method, grand_total_paise FROM orders WHERE id = $1",
            uuid.UUID(bill["order_id"]),
        )
    )[0]
    assert (order["payment_status"], order["payment_method"], order["grand_total_paise"]) == (
        "CAPTURED",
        "SPLIT",
        total,
    )
    inv = await invoice(p, paid["invoice_id"])
    assert (inv["financial_year"], inv["seq"], inv["channel"], inv["supply_kind"]) == (fy, 1, "POS", "INTRA_STATE")
    assert inv["grand_total_paise"] == total == sum(line["total_paise"] for line in inv["lines"])
    assert inv["taxable_paise"] + inv["cgst_paise"] + inv["sgst_paise"] == total and inv["igst_paise"] == 0
    assert {line["kind"] for line in inv["lines"]} == {"ITEM", "FEE"}  # takeaway: the packaging charge is a line
    assert all(line["hsn_sac"] for line in inv["lines"])
    assert sorted((x["method"], x["amount_paise"]) for x in inv["payments"]) == sorted(
        [("CARD", 20_000), ("CASH", total - 20_000)]
    )
    assert inv["seller"]["gstin"].startswith(inv["seller"]["state_code"])

    assert await db_val(papp.db, "SELECT count(*) FROM audit_logs WHERE action = 'pos.payment.take'") == 3


async def test_a_paid_bill_is_final_and_its_invoice_immutable(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    await p.shift(cashier)
    bill = await p.sent(cashier, (s.cola, 2))
    total = (await p.pay(bill, cashier, "CASH"))["grand_total_paise"]
    late = await p.pay(bill, cashier, "CASH", 409, amount_paise=100)
    assert late["code"] == "POS_BILL_NOT_PAYABLE"
    void = await p.call("POST", f"/bills/{bill['id']}/void", p.k.manager, 409, reason="changed mind")
    assert void["code"] == "INVALID_STATE_TRANSITION"  # PAID is final
    shift = await p.call("GET", "/shifts/current", cashier)
    assert shift["cash_sales_paise"] == total  # the drawer keeps the amount, not what was tendered
    assert shift["expected_cash_paise"] == 200_000 + total

    conn = await asyncpg.connect(papp.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # append-only for EVERY role
            await conn.execute("UPDATE invoices SET grand_total_paise = 1")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("DELETE FROM invoices")
    finally:
        await conn.close()


async def test_cash_and_card_rules(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    await p.shift(cashier)
    bill = await p.sent(cashier, (s.biryani_small, 1))
    total = (await p.payments(bill, cashier))["grand_total_paise"]
    over = await p.pay(bill, cashier, "CASH", 422, amount_paise=total + 1)
    assert over["code"] == "POS_OVERPAYMENT"
    change_early = await p.pay(bill, cashier, "CASH", 422, amount_paise=1000, tendered_paise=2000)
    assert change_early["code"] == "VALIDATION_ERROR"  # change only on the tender that settles the bill
    short = await p.pay(bill, cashier, "CASH", 422, amount_paise=1000, tendered_paise=500)
    assert short["code"] == "VALIDATION_ERROR"
    pan = await p.pay(bill, cashier, "CARD", 422, amount_paise=1000, reference="4111111111111111")
    assert pan["code"] == "VALIDATION_ERROR"  # never a card number
    no_ref = await p.pay(bill, cashier, "CARD", 422, amount_paise=1000)
    assert no_ref["code"] == "VALIDATION_ERROR"
    assert await db_val(papp.db, "SELECT count(*) FROM pos_payments") == 0
    other = await p.call("GET", f"/bills/{bill['id']}/payments", p.k.cashier, 403, outlet=p.k.shop.other_outlet)
    assert other["code"] == "PERMISSION_DENIED"  # not this cashier's outlet
    root = Staff(p.k.shop.root, uuid.uuid4())
    wrong_outlet = await p.call("GET", f"/bills/{bill['id']}/payments", root, 404, outlet=p.k.shop.other_outlet)
    assert wrong_outlet["code"] == "NOT_FOUND"  # head office, the wrong outlet's path: not found
    no_shift = await p.pay(bill, p.cashier2, "CASH", 409)
    assert no_shift["code"] == "POS_SHIFT_REQUIRED"  # the money goes in YOUR drawer


async def test_upi_pending_check_and_cancel(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    await p.shift(cashier)
    bill = await p.sent(cashier, (s.biryani_small, 1), (s.cola, 2))
    total = (await p.payments(bill, cashier))["grand_total_paise"]
    first = await p.pay(bill, cashier, "UPI", amount_paise=10_000)
    upi = first["payments"][0]
    assert (upi["status"], first["pending_paise"], first["due_paise"]) == ("PENDING", 10_000, total - 10_000)
    assert upi["pay_url"] and upi["reference"].startswith("mock_pi_")
    second = await p.pay(bill, cashier, "UPI", 409, amount_paise=1000)
    assert second["code"] == "POS_PAYMENT_PENDING"  # one QR out at a time
    blocked = await p.call("POST", f"/bills/{bill['id']}/void", p.k.manager, 409, reason="customer left")
    assert blocked["code"] == "POS_BILL_HAS_PAYMENTS"
    checked = await p.call("POST", f"/bills/{bill['id']}/payments/{upi['id']}/check", cashier)
    assert checked["payments"][0]["status"] == "PENDING"  # not paid yet
    cancelled = await p.call("POST", f"/bills/{bill['id']}/payments/{upi['id']}/cancel", cashier)
    assert (cancelled["payments"][0]["status"], cancelled["due_paise"]) == ("CANCELLED", total)
    assert cancelled["payments"][0]["pay_url"] is None

    # the whole bill by UPI: the customer pays on the provider's page, the cashier checks
    qr = await p.pay(bill, cashier, "UPI")
    pending = next(x for x in qr["payments"] if x["status"] == "PENDING")
    await gateway_pay(papp, pending["reference"])
    paid = await p.call("POST", f"/bills/{bill['id']}/payments/{pending['id']}/check", cashier)
    assert (paid["bill_status"], paid["payment_method"], paid["captured_paise"]) == ("PAID", "UPI", total)
    assert paid["invoice_number"]
    again = await p.call("POST", f"/bills/{bill['id']}/payments/{pending['id']}/check", cashier)
    assert again["invoice_number"] == paid["invoice_number"]  # decided once

    # a cancel that comes too late: the customer had paid -> the payment counts
    bill2 = await p.sent(cashier, (s.cola, 1))
    qr2 = await p.pay(bill2, cashier, "UPI")
    ref = qr2["payments"][0]
    await gateway_pay(papp, ref["reference"])
    late = await p.call("POST", f"/bills/{bill2['id']}/payments/{ref['id']}/cancel", cashier)
    assert (late["payments"][0]["status"], late["bill_status"]) == ("CAPTURED", "PAID")
    numbers = [r["number"] for r in await db_rows(papp.db, "SELECT number FROM invoices ORDER BY seq")]
    assert [n[-6:] for n in numbers] == ["000001", "000002"]  # gap-free


async def test_wallet_with_the_customers_code(papp: DbApp) -> None:
    p = await pos(papp)
    s, cashier = p.k.shop, p.k.cashier
    phone = "+919811100001"
    _, customer_id = await customer(papp, phone)
    await p.fund(customer_id, 15_000)
    await p.shift(cashier)
    bill = await p.sent(cashier, (s.biryani_small, 2))
    total = (await p.payments(bill, cashier))["grand_total_paise"]
    assert total > 15_000

    sent = await p.call("POST", f"/bills/{bill['id']}/payments/wallet-code", cashier, phone=phone, amount_paise=15_000)
    assert sent["sent_to"] != phone and sent["expires_in_s"] > 0
    resp = await papp.client.get("/debug/otp-mailbox", params={"destination": phone, "channel": "sms"})
    assert "Rs 150.00" in resp.json()["data"]["body"]  # the SMS says what it approves
    code = await otp_from_mailbox(papp.client, phone)
    wrong = await p.pay(bill, cashier, "WALLET", 400, phone=phone, amount_paise=15_000, code="000000")
    assert wrong["code"] == "OTP_INVALID"
    bigger = await p.pay(bill, cashier, "WALLET", 400, phone=phone, amount_paise=15_001, code=code)
    assert bigger["code"] == "OTP_INVALID"  # the code approves exactly 150.00 on this bill
    paid = await p.pay(bill, cashier, "WALLET", phone=phone, amount_paise=15_000, code=code)
    assert (paid["captured_paise"], paid["bill_status"]) == (15_000, "SENT")
    order = (await db_rows(papp.db, "SELECT customer_id FROM orders WHERE id = $1", uuid.UUID(bill["order_id"])))[0]
    assert order["customer_id"] == customer_id  # the walk-in is now known (a refund knows whose wallet)
    balance = await db_val(papp.db, "SELECT balance_paise FROM wallet_accounts WHERE customer_id = $1", customer_id)
    assert balance == 0
    entry = await db_rows(
        papp.db,
        "SELECT kind, amount_paise, reference_type FROM ledger_entries"
        " WHERE customer_id = $1 AND kind = 'ORDER_PAYMENT'",
        customer_id,
    )
    assert [(e["kind"], e["amount_paise"], e["reference_type"]) for e in entry] == [
        ("ORDER_PAYMENT", 15_000, "pos_payment")
    ]
    reused = await p.pay(bill, cashier, "WALLET", 400, phone=phone, amount_paise=1000, code=code)
    assert reused["code"] == "OTP_INVALID"  # consumed

    # not enough in the wallet: nothing is written and the code stays usable once topped up
    await p.call("POST", f"/bills/{bill['id']}/payments/wallet-code", cashier, phone=phone, amount_paise=1000)
    code2 = await otp_from_mailbox(papp.client, phone)
    poor = await p.pay(bill, cashier, "WALLET", 409, phone=phone, amount_paise=1000, code=code2)
    assert poor["code"] == "INSUFFICIENT_WALLET_BALANCE"
    await p.fund(customer_id, 1000)
    ok = await p.pay(bill, cashier, "WALLET", phone=phone, amount_paise=1000, code=code2)
    assert ok["captured_paise"] == 16_000
    done = await p.pay(bill, cashier, "CASH")
    assert (done["bill_status"], done["payment_method"]) == ("PAID", "SPLIT")

    unknown = await p.call(
        "POST", f"/bills/{bill['id']}/payments/wallet-code", cashier, 409, phone="+919899999999", amount_paise=100
    )
    assert unknown["code"] == "POS_BILL_NOT_PAYABLE"  # paid now
    bill2 = await p.sent(cashier, (s.cola, 1))
    nobody = await p.call(
        "POST", f"/bills/{bill2['id']}/payments/wallet-code", cashier, phone="+919899999999", amount_paise=100
    )
    assert set(nobody) == set(sent)  # the same answer for a phone without an account
    no_sms = await papp.client.get("/debug/otp-mailbox", params={"destination": "+919899999999", "channel": "sms"})
    assert no_sms.status_code == 404
    rows = await db_rows(
        papp.db,
        "SELECT coalesce(before::text, '') || coalesce(after::text, '') AS p FROM audit_logs"
        " WHERE action LIKE 'pos.payment.%'",
    )
    assert not any(code in r["p"] or code2 in r["p"] for r in rows)  # the code is never stored in the audit


async def test_shift_close_x_and_z_reports(papp: DbApp) -> None:
    p = await pos(papp)  # POS_VARIANCE_REASON_PAISE: the default 10000 (Rs 100)
    s, cashier = p.k.shop, p.k.cashier
    shift = await p.shift(cashier, 100_000)
    await p.call("POST", f"/shifts/{shift['id']}/cash", cashier, kind="CASH_OUT", amount_paise=20_000, reason="milk")
    held = await p.bill(cashier)
    held = await p.add(held, cashier, s.cola, 1)
    await p.call("POST", f"/bills/{held['id']}/hold", cashier)
    unpaid = await p.sent(cashier, (s.biryani_small, 1))
    paid = await p.sent(cashier, (s.cola, 2))
    open_ = await p.bill(cashier)
    total = (await p.pay(paid, cashier, "CASH"))["grand_total_paise"]

    blocked = await p.call("POST", f"/shifts/{shift['id']}/close", cashier, 409, counted_cash_paise=0)
    assert blocked["code"] == "POS_SHIFT_NOT_CLEAR"
    assert "open_bills=1" in blocked["detail"] and "unpaid_sent_bills=1" in blocked["detail"]
    x = await p.call("GET", f"/shifts/{shift['id']}/report", cashier)
    assert (x["kind"], x["bills"]["PAID"], x["bills"]["HELD"], x["bills"]["SENT"]) == ("X", 1, 1, 1)
    assert x["tenders"]["CASH"] == {"count": 1, "amount_paise": total, "change_paise": 0}
    assert x["drawer"]["expected_cash_paise"] == 100_000 + total - 20_000
    assert x["invoices"]["count"] == 1

    await p.call("POST", f"/bills/{open_['id']}/void", p.k.manager, reason="mistake")
    card = await p.pay(unpaid, cashier, "CARD", reference="APR-0001")
    assert card["bill_status"] == "PAID"
    expected = 100_000 + total - 20_000
    off = await p.call("POST", f"/shifts/{shift['id']}/close", cashier, 422, counted_cash_paise=expected - 15_000)
    assert off["code"] == "POS_VARIANCE_REASON_REQUIRED"
    stranger = await p.call("POST", f"/shifts/{shift['id']}/close", p.cashier2, 404, counted_cash_paise=expected)
    assert stranger["code"] == "NOT_FOUND"  # someone else's drawer needs pos:shift_manage
    closed = await p.call(
        "POST",
        f"/shifts/{shift['id']}/close",
        cashier,
        counted_cash_paise=expected - 15_000,
        variance_reason="short change twice",
    )
    assert (closed["status"], closed["variance_paise"], closed["counted_cash_paise"]) == (
        "CLOSED",
        -15_000,
        expected - 15_000,
    )
    again = await p.call(
        "POST", f"/shifts/{shift['id']}/close", cashier, counted_cash_paise=expected - 15_000
    )  # a double tap
    assert again["closed_at"] == closed["closed_at"]
    z = await p.call("GET", f"/shifts/{shift['id']}/report", p.k.manager)
    assert (z["kind"], z["bills"]["PAID"], z["bills"]["VOID"], z["bills"]["HELD"]) == ("Z", 2, 1, 1)
    assert z["tenders"]["CARD"]["count"] == 1 and z["collected_paise"] == total + z["tenders"]["CARD"]["amount_paise"]
    assert z["drawer"]["variance_paise"] == -15_000 and z["drawer"]["variance_reason"] == "short change twice"
    assert z["sales"]["grand_total_paise"] == z["collected_paise"]
    assert z["invoices"]["count"] == 2 and z["invoices"]["first"] < z["invoices"]["last"]
    after = await p.call("POST", "/bills", cashier, 409, fulfilment="TAKEAWAY")
    assert after["code"] == "POS_SHIFT_REQUIRED"
    listing = await p.call("GET", "/shifts?status=CLOSED", p.k.manager)
    assert [x["id"] for x in listing] == [shift["id"]]

    # a manager closes an abandoned drawer
    abandoned = await p.shift(p.cashier2, 50_000)
    by_manager = await p.call("POST", f"/shifts/{abandoned['id']}/close", p.k.manager, counted_cash_paise=50_000)
    assert by_manager["status"] == "CLOSED" and by_manager["closed_by"] == str(p.k.manager.admin_id)


async def test_online_order_is_invoiced_at_delivered_once(papp: DbApp) -> None:
    p = await pos(papp)
    k, s = p.k, p.k.shop
    placed, tickets = await accepted_with_kots(k, (s.biryani_small, 2))
    async with invoicing_consumer(papp) as consumer:
        assert set(await deliver_to(consumer, await order_status_events(consumer))) == {Outcome.PROCESSED}
        assert await db_val(papp.db, "SELECT count(*) FROM invoices") == 0  # not delivered yet
        async with consumer.session_factory() as session, session.begin():  # the service's own gate, called directly
            assert await issue_if_delivered(session, uuid.UUID(placed.order_id)) is None  # CONFIRMED: nothing
    customer_headers = placed.buyer.headers
    early = await papp.client.get(f"/api/v1/customer/orders/{placed.order_id}/invoice", headers=customer_headers)
    assert early.status_code == 404 and early.json()["errors"][0]["code"] == "INVOICE_NOT_ISSUED"
    # 9c-1: a COD order handed over without a rider: the cash goes into the staff member's open drawer
    moved = await papp.client.post(
        k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "PREPARING"}
    )
    assert moved.status_code == 200, moved.text
    await papp.client.post(k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "READY"})
    no_drawer = await papp.client.post(
        k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": "DELIVERED"}
    )
    assert no_drawer.status_code == 409 and no_drawer.json()["errors"][0]["code"] == "POS_SHIFT_REQUIRED"
    manager_shift = await p.shift(k.manager)
    for to in ("DELIVERED",):
        resp = await papp.client.post(
            k.orders(f"/{placed.order_id}/status"), headers=k.manager.headers, json={"to": to}
        )
        assert resp.status_code == 200, resp.text
    order = await db_rows(
        papp.db, "SELECT payment_status, captured_paise, payable_paise FROM orders WHERE id = $1::uuid", placed.order_id
    )
    assert order[0]["payment_status"] == "CAPTURED" and order[0]["captured_paise"] == order[0]["payable_paise"]
    handover = await db_rows(
        papp.db,
        "SELECT kind, amount_paise, shift_id::text AS shift FROM pos_cash_movements WHERE order_id = $1::uuid",
        placed.order_id,
    )
    assert [(m["kind"], m["amount_paise"], m["shift"]) for m in handover] == [
        ("COD_HANDOVER", order[0]["payable_paise"], manager_shift["id"])
    ]
    async with invoicing_consumer(papp) as consumer:
        events = [e for e in await order_status_events(consumer) if e.published_at is None]
        delivered = [e for e in events if e.payload.get("status") == "DELIVERED"]
        assert len(delivered) == 1
        assert await deliver_to(consumer, [*delivered, *delivered]) == [Outcome.PROCESSED, Outcome.DUPLICATE]
    rows = await db_rows(papp.db, "SELECT channel, seq, grand_total_paise, payments FROM invoices")
    assert [(r["channel"], r["seq"]) for r in rows] == [("ONLINE", 1)]
    mine = await papp.client.get(f"/api/v1/customer/orders/{placed.order_id}/invoice", headers=customer_headers)
    assert mine.status_code == 200, mine.text
    inv = mine.json()["data"]
    assert inv["grand_total_paise"] == sum(line["total_paise"] for line in inv["lines"])
    assert {line["kind"] for line in inv["lines"]} >= {"ITEM"}
    other_headers, _ = await customer(papp, "+919811100099")
    theirs = await papp.client.get(f"/api/v1/customer/orders/{placed.order_id}/invoice", headers=other_headers)
    assert theirs.status_code == 404  # another customer's order: the same 404

    # a counter sale at the same outlet continues the SAME series (one numbering per outlet per FY)
    await p.shift(k.cashier)
    bill = await p.sent(k.cashier, (s.cola, 1))
    paid = await p.pay(bill, k.cashier, "CASH")
    assert paid["invoice_number"].endswith("/000002")
    fy, _ = fy_now()
    listing = await papp.client.get(
        f"/api/v1/admin/outlets/{k.outlet}/invoices", headers=k.cashier.headers, params={"financial_year": fy}
    )
    assert [x["seq"] for x in listing.json()["data"]] == [2, 1]
    page = await papp.client.get(
        f"/api/v1/admin/outlets/{k.outlet}/invoices",
        headers=k.cashier.headers,
        params={"financial_year": fy, "before_seq": 2},
    )
    assert [x["seq"] for x in page.json()["data"]] == [1]
    assert tickets


async def test_invoice_series_on_the_outlet(papp: DbApp) -> None:
    p = await pos(papp)
    root, outlet = p.k.shop.root, p.k.outlet
    base = f"/api/v1/admin/outlets/{outlet}"
    renamed = await papp.client.patch(base, headers=root, json={"invoice_series": "blr1"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["invoice_series"] == "BLR1"
    clash = await papp.client.patch(
        f"/api/v1/admin/outlets/{p.k.shop.other_outlet}", headers=root, json={"invoice_series": "BLR1"}
    )
    assert clash.status_code == 409
    bad = await papp.client.patch(base, headers=root, json={"invoice_series": "1ABC"})
    assert bad.status_code == 422  # a custom series starts with a letter (digits-only ones are the DB's)
    await p.shift(p.k.cashier)
    bill = await p.sent(p.k.cashier, (p.k.shop.cola, 1))
    paid = await p.pay(bill, p.k.cashier, "CASH")
    assert paid["invoice_number"].startswith("BLR1/") and len(paid["invoice_number"]) <= 16
    locked = await papp.client.patch(base, headers=root, json={"invoice_series": "BLR2"})
    assert locked.status_code == 409 and locked.json()["errors"][0]["code"] == "INVOICE_SERIES_LOCKED"
