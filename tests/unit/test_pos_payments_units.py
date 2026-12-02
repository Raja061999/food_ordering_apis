"""
7c-2 units (no DB): financial years (April - March in the outlet's zone) and the 16-character invoice number, the
invoice Builder's refusals, the tender registry and the order's payment method, the X / Z report arithmetic as a
property (expected cash, collected, variance), the close blockers, the payment request's rules (no card numbers,
WALLET needs its code), and the OTP binding (a code for one bill + amount is worthless for another; no binding = the
old hash unchanged).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.pos import BILL_TRANSITIONS, BillStatus, PosPaymentStatus, Tender
from app.modules.auth.otp import OtpService
from app.modules.invoices.builder import InvoiceBuilder, InvoiceMismatchError, fee_lines
from app.modules.invoices.numbering import fy_label, fy_short, fy_start_year, invoice_number
from app.modules.pos.payments import PAN_LIKE, TENDERS, order_method, totals_of, wallet_binding
from app.modules.pos.schemas import PaymentIn
from app.modules.pos.shifts import ShiftFigures, blockers, report
from app.modules.pos.states import ENTRY_VALUES
from tests.conftest import make_settings

IST = "Asia/Kolkata"


@pytest.mark.parametrize(
    ("instant", "start"),
    [
        (datetime(2027, 3, 31, 18, 29, 59, tzinfo=UTC), 2026),  # 31 Mar 23:59:59 IST
        (datetime(2027, 3, 31, 18, 30, tzinfo=UTC), 2027),  # 1 Apr 00:00 IST (still 31 Mar in UTC)
        (datetime(2026, 4, 1, 0, 0, tzinfo=UTC), 2026),
        (datetime(2026, 1, 15, 9, 0, tzinfo=UTC), 2025),
    ],
)
def test_the_financial_year_turns_on_1_april_in_the_outlets_zone(instant: datetime, start: int) -> None:
    assert fy_start_year(instant, IST) == start


def test_invoice_numbers_fit_the_gst_limit() -> None:
    assert (fy_label(2026), fy_short(2026), fy_label(2099)) == ("2026-27", "2627", "2099-00")
    assert invoice_number("BLR1", 2026, 123) == "BLR1/2627/000123"
    assert len(invoice_number("ZZZZ", 2099, 999_999)) == 16
    with pytest.raises(ValueError, match="out of range"):
        invoice_number("A", 2026, 1_000_000)


def test_tenders_registry_and_the_orders_method() -> None:
    assert set(TENDERS) == set(Tender) and all(TENDERS[t].method is t for t in Tender)
    assert {t.value for t in Tender} <= {m.value for m in PaymentMethod}  # every tender is an order method
    rows = [SimpleNamespace(method="CASH", status="CAPTURED", amount_paise=10)]
    assert order_method(rows) is PaymentMethod.CASH  # type: ignore[arg-type]
    rows.append(SimpleNamespace(method="UPI", status="FAILED", amount_paise=5))
    assert order_method(rows) is PaymentMethod.CASH  # type: ignore[arg-type]  # a failed tender does not count
    rows.append(SimpleNamespace(method="CARD", status="CAPTURED", amount_paise=5))
    assert order_method(rows) is PaymentMethod.SPLIT  # type: ignore[arg-type]
    assert BillStatus.PAID in ENTRY_VALUES and BILL_TRANSITIONS[BillStatus.PAID] == frozenset()


@settings(max_examples=200, deadline=None)
@given(
    total=st.integers(1, 2_000_000),
    cuts=st.lists(st.floats(0, 1), max_size=5),
    pending=st.booleans(),
)
def test_split_tenders_never_exceed_the_total(total: int, cuts: list[float], pending: bool) -> None:
    """Any split of the total into tenders: due falls to 0 exactly when the captured tenders reach the total."""
    points = sorted({0, total, *(int(c * total) for c in cuts)})
    parts = [b - a for a, b in pairwise(points) if b > a]
    rows: list[Any] = [SimpleNamespace(status="CAPTURED", amount_paise=a) for a in parts]
    if pending and len(rows) > 1:
        rows[-1].status = PosPaymentStatus.PENDING.value
    t = totals_of(SimpleNamespace(grand_total_paise=total), rows)  # type: ignore[arg-type]
    assert t.captured_paise + t.pending_paise == total and t.due_paise == 0
    assert t.settled is (not (pending and len(rows) > 1))


def _figures(**kw: Any) -> ShiftFigures:
    base: dict[str, Any] = {
        "bills": {},
        "sales": {},
        "tenders": {},
        "cash_in_paise": 0,
        "cash_out_paise": 0,
        "pending_payments": 0,
        "invoices": {"count": 0, "first": None, "last": None},
    }
    return ShiftFigures(**{**base, **kw})


@settings(max_examples=200, deadline=None)
@given(
    float_=st.integers(0, 500_000),
    cash=st.integers(0, 1_000_000),
    card=st.integers(0, 1_000_000),
    cash_in=st.integers(0, 100_000),
    cash_out=st.integers(0, 100_000),
    counted=st.integers(0, 2_000_000),
)
def test_the_drawer_arithmetic(float_: int, cash: int, card: int, cash_in: int, cash_out: int, counted: int) -> None:
    shift: Any = SimpleNamespace(
        id=uuid.uuid4(),
        outlet_id=uuid.uuid4(),
        cashier_id=uuid.uuid4(),
        opening_float_paise=float_,
        opened_at=datetime(2026, 10, 28, 4, tzinfo=UTC),
    )
    f = _figures(
        tenders={
            "CASH": {"count": 1, "amount_paise": cash, "change_paise": 7},
            "CARD": {"count": 1, "amount_paise": card, "change_paise": 0},
        },
        cash_in_paise=cash_in,
        cash_out_paise=cash_out,
    )
    z = report(shift, f, kind="Z", as_of=datetime(2026, 10, 28, 12, tzinfo=UTC), counted_cash_paise=counted)
    drawer = z["drawer"]
    assert drawer["expected_cash_paise"] == float_ + cash + cash_in - cash_out  # change was never kept
    assert drawer["variance_paise"] == counted - drawer["expected_cash_paise"]
    assert z["collected_paise"] == cash + card
    assert set(z["tenders"]) == {t.value for t in Tender}  # every tender listed, zero when unused
    assert z["tenders"]["UPI"] == {"count": 0, "amount_paise": 0, "change_paise": 0}


def test_what_keeps_a_shift_open() -> None:
    assert blockers(_figures(bills={"HELD": 3, "PAID": 9, "VOID": 1})) == {}  # held bills move to whoever resumes
    assert blockers(_figures(bills={"OPEN": 1, "SENT": 2}, pending_payments=1)) == {
        "open_bills": 1,
        "unpaid_sent_bills": 2,
        "pending_payments": 1,
    }


def _order(**kw: Any) -> Any:
    base = {
        "id": uuid.uuid4(),
        "outlet_id": uuid.uuid4(),
        "channel": "POS",
        "supply_kind": "INTRA_STATE",
        "place_of_supply_state": "29",
        "taxable_paise": 9524,
        "cgst_paise": 238,
        "sgst_paise": 238,
        "igst_paise": 0,
        "grand_total_paise": 10_000,
        "item_discount_paise": 0,
        "delivery_discount_paise": 0,
        "breakdown": {"fees": []},
    }
    return SimpleNamespace(**{**base, **kw})


def _item(**kw: Any) -> Any:
    base = {
        "line_no": 1,
        "name": "Thali",
        "label": "1 plate",
        "hsn": "996331",
        "qty": 1,
        "unit_price_paise": 10_000,
        "gross_paise": 10_000,
        "discount_paise": 0,
        "tax_rate_bps": 500,
        "taxable_paise": 9524,
        "cgst_paise": 238,
        "sgst_paise": 238,
        "igst_paise": 0,
        "total_paise": 10_000,
    }
    return SimpleNamespace(**{**base, **kw})


def _outlet() -> Any:
    return SimpleNamespace(
        name="Indiranagar Kitchen",
        gstin="29ABCDE1234F1Z5",
        fssai_number="11223344556677",
        address_line="12, 100 Feet Road",
        city="Bengaluru",
        pincode="560038",
        state_code="29",
    )


def test_the_invoice_builder_refuses_what_does_not_add_up() -> None:
    order = _order()
    good = InvoiceBuilder().of_order(order, [_item()]).sold_by(_outlet()).paid_with([("CASH", 10_000)])
    good.check()
    with pytest.raises(InvoiceMismatchError, match="needs its number"):
        good.build()
    invoice = good.numbered("2026-27", 1, "BLR1/2627/000001").build()
    assert (invoice.number, invoice.grand_total_paise, invoice.seller["gstin"]) == (
        "BLR1/2627/000001",
        10_000,
        "29ABCDE1234F1Z5",
    )
    short_paid = InvoiceBuilder().of_order(order, [_item()]).sold_by(_outlet()).paid_with([("CASH", 9_999)])
    with pytest.raises(InvoiceMismatchError, match="payments"):
        short_paid.check()
    with pytest.raises(InvoiceMismatchError, match="payments"):
        short_paid.numbered("2026-27", 2, "BLR1/2627/000002").build()  # build() checks too: never stored
    wrong_tax = (
        InvoiceBuilder().of_order(order, [_item(cgst_paise=239)]).sold_by(_outlet()).paid_with([("CASH", 10_000)])
    )
    with pytest.raises(InvoiceMismatchError, match="cgst"):
        wrong_tax.check()
    with pytest.raises(InvoiceMismatchError, match="needs its order"):
        InvoiceBuilder().check()
    fees = fee_lines(
        {
            "fees": [
                {"kind": "DELIVERY", "total_paise": 0, "tax": None},  # waived: not a line
                {
                    "kind": "PACKAGING",
                    "sac": "998540",
                    "gross_paise": 1000,
                    "discount_paise": 0,
                    "total_paise": 1000,
                    "tax": {
                        "rate_bps": 1800,
                        "taxable_paise": 847,
                        "cgst_paise": 76,
                        "sgst_paise": 77,
                        "igst_paise": 0,
                    },
                },
            ]
        }
    )
    assert [(f["kind"], f["hsn_sac"], f["total_paise"]) for f in fees] == [("FEE", "998540", 1000)]


def test_the_payment_request_rules() -> None:
    key = "tap-0001-abcdef"
    assert PaymentIn(method=Tender.CASH, client_key=key).request().amount_paise is None  # = everything due
    with pytest.raises(ValidationError, match="CARD needs"):
        PaymentIn(method=Tender.CARD, client_key=key)
    with pytest.raises(ValidationError):
        PaymentIn(method=Tender.CARD, client_key=key, reference="4111 1111 1111 1111")  # spaces / PAN: refused
    with pytest.raises(ValidationError, match="WALLET needs"):
        PaymentIn(method=Tender.WALLET, client_key=key, phone="+919811100001", code="123456")  # no amount
    with pytest.raises(ValidationError, match="CASH only"):
        PaymentIn(method=Tender.UPI, client_key=key, tendered_paise=100)
    with pytest.raises(ValidationError):
        PaymentIn(method=Tender.CASH, client_key="short")
    assert PAN_LIKE.search("411111111111") and not PAN_LIKE.search("APR-482913")


def test_a_wallet_code_is_bound_to_its_bill_and_amount() -> None:
    otp = OtpService(SimpleNamespace(), SimpleNamespace(redis=None, settings=make_settings()))  # type: ignore[arg-type]
    key_id, otp_id, bill = otp.active_key_id, uuid.uuid4(), uuid.uuid4()
    args = (key_id, otp_id, "POS_WALLET", "sms", "+919811100001", "482913")
    bound = otp.code_hash(*args, wallet_binding(bill, 15_000))
    assert bound != otp.code_hash(*args, wallet_binding(bill, 15_001))  # another amount
    assert bound != otp.code_hash(*args, wallet_binding(uuid.uuid4(), 15_000))  # another bill
    assert otp.code_hash(*args) == otp.code_hash(*args, None)  # unbound codes hash exactly as before 7c-2
    body = TEMPLATES[(NotificationEvent.POS_WALLET_OTP, Channel.SMS)].format(
        otp="482913", ttl_minutes=5, amount="150.00", outlet_name="Indiranagar Kitchen"
    )
    assert "Rs 150.00" in body and "Indiranagar Kitchen" in body
