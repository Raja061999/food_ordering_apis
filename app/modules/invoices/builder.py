"""
PURPOSE:    Builder for a GST tax invoice (SPEC 1A item 4: InvoiceBuilder with a Director): turns a placed order (its
            frozen lines, fees and totals), the seller as it is now and the payments into an Invoice row, and refuses
            one whose numbers do not add up.
LAYER:      modules / invoices (domain)
DEPENDS ON: invoices.models, orders.models, outlets.models
USED BY:    invoices.service (issue_for_order), tests

RULE: everything comes from the ORDER's snapshot (order_items, orders.breakdown fees, orders totals), never from the
      live catalog: the invoice shows exactly what was sold and charged. The seller block is copied at issue time
      (a later GSTIN or address change never rewrites an issued invoice).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.common.ids import uuid7
from app.modules.invoices.models import Invoice
from app.modules.orders.models import Order, OrderItem
from app.modules.outlets.models import Outlet


class InvoiceMismatchError(RuntimeError):
    """build() found lines / payments that do not add up to the order: a bug upstream, never a customer error."""


@dataclass(slots=True)
class _Parts:
    invoice_id: uuid.UUID = field(default_factory=uuid7)
    order: Order | None = None
    lines: list[dict[str, Any]] = field(default_factory=list)
    seller: dict[str, Any] | None = None
    payments: list[dict[str, Any]] | None = None
    numbering: tuple[str, int, str] | None = None  # financial year, seq, number


def item_line(item: OrderItem) -> dict[str, Any]:
    return {
        "kind": "ITEM",
        "description": f"{item.name} ({item.label})" if item.label else item.name,
        "hsn_sac": item.hsn,
        "qty": item.qty,
        "unit_price_paise": item.unit_price_paise,
        "gross_paise": item.gross_paise,
        "discount_paise": item.discount_paise,
        "rate_bps": item.tax_rate_bps,
        "taxable_paise": item.taxable_paise,
        "cgst_paise": item.cgst_paise,
        "sgst_paise": item.sgst_paise,
        "igst_paise": item.igst_paise,
        "total_paise": item.total_paise,
    }


def fee_lines(breakdown: dict[str, Any]) -> list[dict[str, Any]]:
    """The charged fees (packaging, delivery) as SAC lines; a waived / zero fee is not a line."""
    out = []
    for fee in breakdown.get("fees", []):
        tax = fee.get("tax")
        if fee["total_paise"] <= 0 or tax is None:
            continue
        out.append(
            {
                "kind": "FEE",
                "description": str(fee["kind"]).replace("_", " ").title() + " charge",
                "hsn_sac": fee.get("sac"),
                "qty": 1,
                "unit_price_paise": fee["gross_paise"],
                "gross_paise": fee["gross_paise"],
                "discount_paise": fee["discount_paise"],
                "rate_bps": tax["rate_bps"],
                "taxable_paise": tax["taxable_paise"],
                "cgst_paise": tax["cgst_paise"],
                "sgst_paise": tax["sgst_paise"],
                "igst_paise": tax["igst_paise"],
                "total_paise": fee["total_paise"],
            }
        )
    return out


def seller_of(outlet: Outlet) -> dict[str, Any]:
    return {
        "name": outlet.name,
        "gstin": outlet.gstin,
        "fssai": outlet.fssai_number,
        "address": outlet.address_line,
        "city": outlet.city,
        "pincode": outlet.pincode,
        "state_code": outlet.state_code,
    }


class InvoiceBuilder:
    """
    PATTERN:      Builder.
    WHY:          An invoice has several independent parts (the order's lines and fees, the seller, the payments, the
                  number) that come from different places at different moments: the number must be taken LAST (under
                  the numbering lock, held as briefly as possible). The builder collects the parts in any order and
                  `build()` refuses an invoice that does not add up, so a bad one is never numbered or stored.
    HOW TO EXTEND: a new part (a B2B buyer GSTIN, a round-off line) = a setter + a check in build(); the Director's
                  recipes decide which channels use it.
    USED BY:      InvoiceDirector (counter sale / online order), invoices.service.
    """

    def __init__(self, invoice_id: uuid.UUID | None = None) -> None:
        self._p = _Parts(invoice_id=invoice_id or uuid7())

    def of_order(self, order: Order, items: Sequence[OrderItem]) -> InvoiceBuilder:
        self._p.order = order
        self._p.lines = [item_line(i) for i in sorted(items, key=lambda i: i.line_no)] + fee_lines(order.breakdown)
        return self

    def sold_by(self, outlet: Outlet) -> InvoiceBuilder:
        self._p.seller = seller_of(outlet)
        return self

    def paid_with(self, payments: Sequence[tuple[str, int]]) -> InvoiceBuilder:
        """(method, paise) pairs; a zero part is left out."""
        self._p.payments = [{"method": m, "amount_paise": a} for m, a in payments if a > 0]
        return self

    def numbered(self, financial_year: str, seq: int, number: str) -> InvoiceBuilder:
        self._p.numbering = (financial_year, seq, number)
        return self

    def check(self) -> None:
        """Every part present and the sums agree with the order (also called before numbering)."""
        p = self._p
        if p.order is None or p.seller is None or p.payments is None:
            raise InvoiceMismatchError("an invoice needs its order, seller and payments")
        o = p.order
        for column in ("taxable_paise", "cgst_paise", "sgst_paise", "igst_paise", "total_paise"):
            total = sum(line[column] for line in p.lines)
            expected = o.grand_total_paise if column == "total_paise" else getattr(o, column)
            if total != expected:
                raise InvoiceMismatchError(f"lines' {column} {total} != order {expected}")
        if o.taxable_paise + o.cgst_paise + o.sgst_paise + o.igst_paise != o.grand_total_paise:
            raise InvoiceMismatchError("order total != taxable + tax")
        paid = sum(x["amount_paise"] for x in p.payments)
        if paid != o.grand_total_paise:
            raise InvoiceMismatchError(f"payments {paid} != grand total {o.grand_total_paise}")

    def build(self) -> Invoice:
        self.check()
        p = self._p
        assert p.order is not None and p.seller is not None and p.payments is not None  # noqa: S101 - check()
        if p.numbering is None:
            raise InvoiceMismatchError("an invoice needs its number")
        o = p.order
        financial_year, seq, number = p.numbering
        return Invoice(
            id=p.invoice_id,
            outlet_id=o.outlet_id,
            order_id=o.id,
            financial_year=financial_year,
            seq=seq,
            number=number,
            channel=o.channel,
            supply_kind=o.supply_kind,
            place_of_supply_state=o.place_of_supply_state,
            seller=p.seller,
            lines=p.lines,
            payments=p.payments,
            taxable_paise=o.taxable_paise,
            cgst_paise=o.cgst_paise,
            sgst_paise=o.sgst_paise,
            igst_paise=o.igst_paise,
            discount_paise=o.item_discount_paise + o.delivery_discount_paise,
            grand_total_paise=o.grand_total_paise,
        )


class InvoiceDirector:
    """
    PATTERN:      Builder Director.
    WHY:          A counter sale and an online order are invoiced from the same parts but paid differently: the
                  counter's tenders are pos_payments rows (cash, card, UPI, wallet: maybe several), an online order's
                  are its wallet part plus the checkout's method. One recipe each, so neither forgets a part.
    HOW TO EXTEND: a new channel (aggregator orders) = a new recipe naming where its payments come from.
    USED BY:      invoices.service.issue_for_order.
    """

    @staticmethod
    def counter_sale(
        order: Order, items: Sequence[OrderItem], outlet: Outlet, tenders: Sequence[tuple[str, int]]
    ) -> InvoiceBuilder:
        return InvoiceBuilder().of_order(order, items).sold_by(outlet).paid_with(tenders)

    @staticmethod
    def online_order(order: Order, items: Sequence[OrderItem], outlet: Outlet) -> InvoiceBuilder:
        method = order.payment_method or "ONLINE"
        tenders = [("WALLET", order.wallet_applied_paise), (method, order.payable_paise)]
        return InvoiceBuilder().of_order(order, items).sold_by(outlet).paid_with(tenders)
