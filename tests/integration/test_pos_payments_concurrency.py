"""
7c-2 concurrency on Postgres, through the API (each request its own pooled connection):
  - eight tills settling eight bills at one outlet at once: invoice seq 1..8, no gap, no duplicate (the
    INVOICE_NUMBER advisory lock + uq_invoices_outlet_fy_seq);
  - a double tap with ONE client key: one payment (the bill lock + uq_pos_payments_bill_key), both answers the same;
  - two tills racing for the last rupee of one bill (different keys): one captures it, the other 422 POS_OVERPAYMENT;
    the bill is never overpaid;
  - a payment WAITS for the bill row lock (held from another connection): the lock a void counts payments under, so
    no payment can slip in between a void's check and its cancel (deterministic: the order lock alone would hide it);
  - a shift close racing a payment into that drawer: either the payment lands first (and is in the Z-report) or it
    finds no open shift (409); the frozen Z-report always matches the drawer's rows.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from tests.conftest import DbApp, DbAppFactory
from tests.integration.cart_support import db_rows, db_val
from tests.integration.pos_support import key, pos

pytestmark = pytest.mark.db


@pytest.fixture
async def papp(make_db_app: DbAppFactory) -> DbApp:
    return await make_db_app(RATE_LIMIT_AUTH=1000, RATE_LIMIT_ADMIN=10_000)


async def test_concurrent_settlements_number_invoices_without_gaps(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, c2 = p.k.shop, p.k.cashier, p.cashier2
    await p.shift(c)
    await p.shift(c2)
    bills = [await p.sent(c if i % 2 else c2, (s.cola, 1 + i % 3)) for i in range(8)]
    calls = [
        papp.client.post(
            p.url(f"/bills/{b['id']}/payments"),
            headers=(c if i % 2 else c2).headers,
            json={"method": "CASH", "client_key": key()},
        )
        for i, b in enumerate(bills)
    ]
    results = await asyncio.gather(*calls)
    assert [r.status_code for r in results] == [200] * 8, [r.text for r in results if r.status_code != 200]
    rows = await db_rows(papp.db, "SELECT seq, number, order_id FROM invoices ORDER BY seq")
    assert [r["seq"] for r in rows] == list(range(1, 9))  # gap-free
    assert len({r["number"] for r in rows}) == 8 and len({r["order_id"] for r in rows}) == 8
    assert sorted(r.json()["data"]["invoice_number"] for r in results) == [r["number"] for r in rows]


async def test_a_double_tap_takes_one_payment(papp: DbApp) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    await p.shift(c)
    bill = await p.sent(c, (s.biryani_small, 1))
    tap = {"method": "CARD", "client_key": key(), "amount_paise": 5000, "reference": "APR-1234"}
    url = p.url(f"/bills/{bill['id']}/payments")
    a, b = await asyncio.gather(
        papp.client.post(url, headers=c.headers, json=tap), papp.client.post(url, headers=c.headers, json=tap)
    )
    assert (a.status_code, b.status_code) == (200, 200), (a.text, b.text)
    assert a.json()["data"]["payments"] == b.json()["data"]["payments"]
    assert await db_val(papp.db, "SELECT count(*) FROM pos_payments") == 1


async def test_two_tills_racing_for_the_last_rupee_never_overpay(papp: DbApp) -> None:
    p = await pos(papp)
    s, c, c2 = p.k.shop, p.k.cashier, p.cashier2
    await p.shift(c)
    await p.shift(c2)
    bill = await p.sent(c, (s.biryani_small, 1))
    total = (await p.payments(bill, c))["grand_total_paise"]
    url = p.url(f"/bills/{bill['id']}/payments")
    results = await asyncio.gather(
        *[
            papp.client.post(
                url, headers=who.headers, json={"method": "CASH", "client_key": key(), "amount_paise": total}
            )
            for who in (c, c2, c, c2)
        ]
    )
    codes = sorted(r.status_code for r in results)
    assert codes[0] == 200 and codes.count(200) == 1, [r.text for r in results]
    losers = {r.json()["errors"][0]["code"] for r in results if r.status_code != 200}
    assert losers <= {"POS_OVERPAYMENT", "POS_BILL_NOT_PAYABLE"}
    captured = await db_val(papp.db, "SELECT sum(amount_paise) FROM pos_payments WHERE status = 'CAPTURED'")
    assert captured == total
    assert await db_val(papp.db, "SELECT count(*) FROM invoices") == 1


@pytest.mark.parametrize("payment_first", [True, False])
async def test_a_close_racing_a_payment_keeps_the_z_report_true(papp: DbApp, payment_first: bool) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    shift = await p.shift(c, 0)
    paid = await p.sent(c, (s.cola, 1))
    total = (await p.pay(paid, c, "CASH"))["grand_total_paise"]
    pay = papp.client.post(
        p.url("/shifts/" + shift["id"] + "/cash"),
        headers=c.headers,
        json={"kind": "CASH_IN", "amount_paise": 700, "reason": "float top-up"},
    )
    close = papp.client.post(
        p.url(f"/shifts/{shift['id']}/close"),
        headers=c.headers,
        json={"counted_cash_paise": total + 700, "variance_reason": "race"},
    )
    first, second = (pay, close) if payment_first else (close, pay)
    r1, r2 = await asyncio.gather(first, second)
    by_kind = {"pay": r1 if payment_first else r2, "close": r2 if payment_first else r1}
    assert by_kind["close"].status_code == 200, by_kind["close"].text
    assert by_kind["pay"].status_code in (200, 409), by_kind["pay"].text
    z = await p.call("GET", f"/shifts/{shift['id']}/report", c)
    in_drawer = await db_val(
        papp.db, "SELECT coalesce(sum(amount_paise), 0) FROM pos_cash_movements WHERE shift_id = $1::uuid", shift["id"]
    )
    assert z["drawer"]["cash_in_paise"] == in_drawer  # nothing slipped in after the figures were read
    assert in_drawer == (700 if by_kind["pay"].status_code == 200 else 0)
    if by_kind["pay"].status_code == 409:
        assert by_kind["pay"].json()["errors"][0]["code"] == "POS_SHIFT_REQUIRED"


async def test_a_payment_waits_for_the_bill_lock(papp: DbApp) -> None:
    p = await pos(papp)
    s, c = p.k.shop, p.k.cashier
    await p.shift(c)
    bill = await p.sent(c, (s.cola, 1))
    conn = await asyncpg.connect(papp.db.admin_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        tx = conn.transaction()
        await tx.start()
        # FOR NO KEY UPDATE (another writer of the bill): it does NOT conflict with the payment row's FK check (FOR KEY
        # SHARE), only with the payment's own FOR UPDATE, so this proves the explicit lock, not the foreign key
        await conn.execute("SELECT 1 FROM pos_bills WHERE id = $1::uuid FOR NO KEY UPDATE", bill["id"])
        paying = asyncio.ensure_future(  # a PART payment: it never writes the bill row itself, only the lock stops it
            papp.client.post(
                p.url(f"/bills/{bill['id']}/payments"),
                headers=c.headers,
                json={"method": "CARD", "client_key": key(), "amount_paise": 100, "reference": "APR-77"},
            )
        )
        await asyncio.sleep(0.5)
        assert not paying.done()  # blocked on the bill row
        assert await db_val(papp.db, "SELECT count(*) FROM pos_payments") == 0
        await tx.rollback()
        resp = await asyncio.wait_for(paying, 10)
        assert resp.status_code == 200 and resp.json()["data"]["captured_paise"] == 100
    finally:
        await conn.close()
