"""
PURPOSE:    Request / response models of the POS admin API (7c-1 bills; 7c-2 payments, shift close, X / Z reports).
LAYER:      modules / pos (HTTP schemas)
DEPENDS ON: pydantic, pos.models, pos.pricing, cart.schemas (PricingOut), static_data.pos
USED BY:    pos.router_admin
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.common.static_data.pos import Fulfilment, ManualCashKind, Tender
from app.modules.auth.schemas import OtpCode, Phone
from app.modules.cart.schemas import PricingOut
from app.modules.pos.models import PosBill, PosBillLine, PosShift
from app.modules.pos.payments import PaymentView, TenderRequest, payment_rows
from app.modules.pos.pricing import PricedBill

ClientKey = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$"),
    Field(
        description="Made by the till per tap (a UUID): the same key again = the same payment", examples=["b2f7c1d0-9a"]
    ),
]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Versioned(_In):
    expected_version: int | None = Field(default=None, description="The bill version you saw (409 if it changed)")


class ShiftOpenIn(_In):
    opening_float_paise: int = Field(ge=0, le=5_000_000, examples=[200000], description="Cash in the drawer at start")


class CashIn(_In):
    kind: ManualCashKind = Field(examples=["CASH_OUT"], description="CASH_IN / CASH_OUT (COD kinds are automatic)")
    amount_paise: int = Field(gt=0, le=5_000_000)
    reason: str = Field(min_length=3, max_length=200, examples=["Milk from the shop next door"])


class ShiftOut(BaseModel):
    id: uuid.UUID
    outlet_id: uuid.UUID
    cashier_id: uuid.UUID
    status: str
    opened_at: datetime
    opening_float_paise: int
    cash_sales_paise: int = Field(description="Cash kept from sales (tendered - change)")
    cash_in_paise: int
    cash_out_paise: int
    rider_cash_paise: int = Field(default=0, description="9c-1: riders' COD cash deposited here, net of reversals")
    cod_handover_paise: int = Field(default=0, description="9c-1: COD cash taken at the counter (no rider leg)")
    expected_cash_paise: int = Field(
        description="Float + cash sales + cash in - cash out + rider COD deposits + counter COD handovers"
    )
    closed_at: datetime | None = None
    closed_by: uuid.UUID | None = None
    counted_cash_paise: int | None = None
    variance_paise: int | None = Field(default=None, description="Counted - expected (+ over, - short)")
    variance_reason: str | None = None

    @classmethod
    def of(cls, shift: PosShift, drawer: dict[str, int]) -> ShiftOut:
        return cls(
            id=shift.id,
            outlet_id=shift.outlet_id,
            cashier_id=shift.cashier_id,
            status=shift.status,
            opened_at=shift.opened_at,
            closed_at=shift.closed_at,
            closed_by=shift.closed_by,
            counted_cash_paise=shift.counted_cash_paise,
            variance_paise=shift.variance_paise,
            variance_reason=shift.variance_reason,
            **drawer,
        )


class ShiftCloseIn(_In):
    counted_cash_paise: int = Field(ge=0, le=50_000_000, examples=[734500], description="Cash counted in the drawer")
    variance_reason: str | None = Field(
        default=None, min_length=3, max_length=200, examples=["Gave Rs 20 short change twice"]
    )


class ShiftSummaryOut(BaseModel):
    id: uuid.UUID
    cashier_id: uuid.UUID
    status: str
    opened_at: datetime
    closed_at: datetime | None
    variance_paise: int | None

    @classmethod
    def of(cls, shift: PosShift) -> ShiftSummaryOut:
        return cls.model_validate(shift, from_attributes=True)


class TenderTotalsOut(BaseModel):
    count: int
    amount_paise: int
    change_paise: int


class DrawerOut(BaseModel):
    opening_float_paise: int
    cash_sales_paise: int
    cash_in_paise: int
    cash_out_paise: int
    rider_cash_paise: int = Field(default=0, description="9c-1: riders' COD cash deposited here, net of reversals")
    rider_cash_deposits_paise: int = 0
    rider_cash_reversals_paise: int = 0
    cod_handover_paise: int = Field(default=0, description="9c-1: COD cash taken at the counter (no rider leg)")
    expected_cash_paise: int
    counted_cash_paise: int | None
    variance_paise: int | None
    variance_reason: str | None


class InvoiceRangeOut(BaseModel):
    count: int
    first: str | None = Field(examples=["BLR1/2627/000101"])
    last: str | None = Field(examples=["BLR1/2627/000164"])


class ShiftReportOut(BaseModel):
    """X-report (`kind` X: an open shift, as of now) or Z-report (`kind` Z: frozen at close)."""

    kind: str = Field(examples=["Z"])
    shift_id: uuid.UUID
    outlet_id: uuid.UUID
    cashier_id: uuid.UUID
    opened_at: datetime
    as_of: datetime
    closed_by: uuid.UUID | None
    bills: dict[str, int] = Field(description="Count per bill status (+ `discounted`) of the shift's bills")
    sales: dict[str, int] = Field(description="The PAID bills' totals: subtotal, discount, packaging, GST, total")
    tenders: dict[str, TenderTotalsOut] = Field(description="CASH / CARD / UPI / WALLET taken by this drawer")
    collected_paise: int
    drawer: DrawerOut
    invoices: InvoiceRangeOut


class BillOpenIn(_In):
    fulfilment: Fulfilment = Field(examples=["TAKEAWAY"], description="TAKEAWAY or DINE_IN")
    table_no: str | None = Field(default=None, min_length=1, max_length=10, examples=["T4"])
    customer_name: str | None = Field(default=None, min_length=1, max_length=60, examples=["Ravi"])

    @model_validator(mode="after")
    def _check(self) -> BillOpenIn:
        if self.fulfilment is Fulfilment.DELIVERY:
            raise ValueError("a counter sale is TAKEAWAY or DINE_IN")
        if self.fulfilment is Fulfilment.DINE_IN and not self.table_no:
            raise ValueError("DINE_IN needs a table_no")
        return self


class AddItemIn(_Versioned):
    variant_id: uuid.UUID
    qty: int = Field(default=1, ge=1, le=999)


class QtyIn(_Versioned):
    qty: int = Field(ge=1, le=999)


class DiscountIn(_Versioned):
    percent_bps: int = Field(ge=0, le=10_000, examples=[1000], description="1000 = 10 % off; 0 removes the discount")


class VoidIn(_Versioned):
    reason: str = Field(min_length=3, max_length=200, examples=["Customer left"])


class ActionIn(_Versioned):
    pass


class BillLineOut(BaseModel):
    line_no: int
    variant_id: uuid.UUID
    name: str
    label: str
    qty: int
    unit_price_paise: int
    total_paise: int = Field(description="After the discount, with GST as configured (TAX_MODE)")
    available: bool
    unavailable_reason: str | None


class BillSummaryOut(BaseModel):
    id: uuid.UUID
    status: str = Field(examples=["OPEN"])
    fulfilment: str
    table_no: str | None
    customer_name: str | None
    shift_id: uuid.UUID
    order_id: uuid.UUID | None
    version: int
    created_at: datetime

    @classmethod
    def of(cls, bill: PosBill) -> BillSummaryOut:
        return cls.model_validate(bill, from_attributes=True)


class BillOut(BillSummaryOut):
    discount_bps: int
    held_at: datetime | None
    sent_at: datetime | None
    paid_at: datetime | None
    voided_at: datetime | None
    void_reason: str | None
    lines: list[BillLineOut]
    pricing: PricingOut
    sendable: bool = Field(description="OPEN, has lines and nothing blocks it (checkout_ready)")

    @classmethod
    def view(cls, bill: PosBill, lines: list[PosBillLine], priced: PricedBill) -> BillOut:
        pricing = PricingOut.of(priced.breakdown)
        by_position: dict[int, Any] = {ln.line_no: ln for ln in pricing.lines}
        out_lines = []
        for position, line in enumerate(lines, start=1):
            p = by_position[position]
            out_lines.append(
                BillLineOut(
                    line_no=line.line_no,
                    variant_id=line.variant_id,
                    name=p.name,
                    label=p.label,
                    qty=line.qty,
                    unit_price_paise=p.unit_price_paise,
                    total_paise=p.total_paise,
                    available=p.available,
                    unavailable_reason=p.unavailable_reason,
                )
            )
        summary = BillSummaryOut.of(bill).model_dump()
        return cls(
            **summary,
            discount_bps=bill.discount_bps,
            held_at=bill.held_at,
            sent_at=bill.sent_at,
            paid_at=bill.paid_at,
            voided_at=bill.voided_at,
            void_reason=bill.void_reason,
            lines=out_lines,
            pricing=pricing,
            sendable=bill.status == "OPEN" and bool(lines) and pricing.checkout_ready,
        )


# ---------------------------------------------------------------- 7c-2: payments
class PaymentIn(_In):
    method: Tender = Field(examples=["CASH"])
    client_key: ClientKey
    amount_paise: int | None = Field(
        default=None, gt=0, le=50_000_000, description="What this tender pays; omitted = everything still due"
    )
    tendered_paise: int | None = Field(default=None, gt=0, le=50_000_000, description="CASH: handed over")
    reference: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9-]{4,32}$", examples=["APR-482913"], description="CARD: approval code"
    )
    phone: Phone | None = Field(default=None, description="WALLET: the customer's phone")
    code: OtpCode | None = Field(default=None, description="WALLET: the code the customer received")

    @model_validator(mode="after")
    def _check(self) -> PaymentIn:
        if self.method is not Tender.CASH and self.tendered_paise is not None:
            raise ValueError("tendered_paise is for CASH only")
        if self.method is Tender.CARD and not self.reference:
            raise ValueError("CARD needs the terminal's reference")
        if self.method is not Tender.CARD and self.reference is not None:
            raise ValueError("reference is for CARD only")
        if self.method is Tender.WALLET and not (self.phone and self.code and self.amount_paise):
            raise ValueError("WALLET needs phone, code and amount_paise")
        return self

    def request(self) -> TenderRequest:
        return TenderRequest(
            method=self.method,
            client_key=self.client_key,
            amount_paise=self.amount_paise,
            tendered_paise=self.tendered_paise,
            reference=self.reference,
            phone=self.phone,
            code=self.code,
        )


class WalletCodeIn(_In):
    phone: Phone
    amount_paise: int = Field(gt=0, le=50_000_000, description="The code approves exactly this amount on this bill")


class WalletCodeOut(BaseModel):
    sent_to: str = Field(examples=["+91******3201"])
    expires_in_s: int
    resend_after_s: int


class PaymentOut(BaseModel):
    id: uuid.UUID
    method: str = Field(examples=["UPI"])
    status: str = Field(examples=["PENDING"])
    amount_paise: int
    tendered_paise: int | None
    change_paise: int | None
    reference: str | None
    pay_url: str | None = Field(description="UPI while PENDING: what the QR encodes")
    shift_id: uuid.UUID
    created_at: datetime


class BillPaymentsOut(BaseModel):
    bill_id: uuid.UUID
    bill_status: str = Field(examples=["SENT"])
    bill_version: int
    order_id: uuid.UUID
    grand_total_paise: int
    captured_paise: int
    pending_paise: int
    due_paise: int = Field(description="What a new payment may still cover (a pending UPI holds its amount)")
    change_paise: int = Field(description="Cash handed back on this bill")
    payment_method: str | None = Field(description="The order's, once PAID: the one tender, or SPLIT")
    payments: list[PaymentOut]
    invoice_id: uuid.UUID | None
    invoice_number: str | None = Field(examples=["BLR1/2627/000123"])

    @classmethod
    def of(cls, view: PaymentView) -> BillPaymentsOut:
        return cls(
            bill_id=view.bill.id,
            bill_status=view.bill.status,
            bill_version=view.bill.version,
            order_id=view.order.id,
            grand_total_paise=view.totals.grand_total_paise,
            captured_paise=view.totals.captured_paise,
            pending_paise=view.totals.pending_paise,
            due_paise=view.totals.due_paise,
            change_paise=sum(p.change_paise or 0 for p in view.payments if p.status == "CAPTURED"),
            payment_method=view.order.payment_method,
            payments=[PaymentOut(**row) for row in payment_rows(view)],
            invoice_id=view.invoice.id if view.invoice else None,
            invoice_number=view.invoice.number if view.invoice else None,
        )
