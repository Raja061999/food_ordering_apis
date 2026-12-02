"""
PURPOSE:    Response models of the invoice endpoints (7c-2): the GST tax invoice as JSON (the PDF comes with the
            reporting / media phase).
LAYER:      modules / invoices (HTTP schemas)
DEPENDS ON: pydantic, invoices.models
USED BY:    invoices.router_admin, invoices.router_customer
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.modules.invoices.models import Invoice


class SellerOut(BaseModel):
    name: str
    gstin: str = Field(examples=["29ABCDE1234F1Z5"])
    fssai: str = Field(examples=["11223344556677"])
    address: str
    city: str
    pincode: str
    state_code: str = Field(examples=["29"])


class InvoiceLineOut(BaseModel):
    kind: str = Field(examples=["ITEM"], description="ITEM, or FEE (packaging / delivery)")
    description: str = Field(examples=["Chicken Biryani (500 g)"])
    hsn_sac: str | None = Field(examples=["996331"])
    qty: int
    unit_price_paise: int
    gross_paise: int
    discount_paise: int
    rate_bps: int = Field(examples=[500], description="GST rate: 500 = 5 %")
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    total_paise: int


class InvoicePaymentOut(BaseModel):
    method: str = Field(examples=["CASH"])
    amount_paise: int


class InvoiceSummaryOut(BaseModel):
    id: uuid.UUID
    number: str = Field(examples=["BLR1/2627/000123"])
    financial_year: str = Field(examples=["2026-27"])
    seq: int
    order_id: uuid.UUID
    channel: str = Field(examples=["POS"])
    issued_at: datetime
    grand_total_paise: int

    @classmethod
    def of(cls, invoice: Invoice) -> InvoiceSummaryOut:
        return cls.model_validate(invoice, from_attributes=True)


class InvoiceOut(InvoiceSummaryOut):
    """A GST tax invoice: seller, place of supply, lines with HSN / SAC and their GST, totals, payments."""

    outlet_id: uuid.UUID
    supply_kind: str = Field(examples=["INTRA_STATE"])
    place_of_supply_state: str = Field(examples=["29"])
    seller: SellerOut
    lines: list[InvoiceLineOut]
    payments: list[InvoicePaymentOut]
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    discount_paise: int

    @classmethod
    def of(cls, invoice: Invoice) -> InvoiceOut:
        return cls.model_validate(invoice, from_attributes=True)
