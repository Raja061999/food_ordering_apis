"""
PURPOSE:    Issue an order's GST invoice exactly once (7c-2, ADR 0032) and read invoices back.
            - a counter sale: by pos.payments, in the transaction of the payment that settles the bill (D5);
            - an online order: by the `invoicing` consumer when the order is DELIVERED (D5).
LAYER:      modules / invoices (application)
DEPENDS ON: invoices (builder, numbering, models, errors), orders.models, outlets.models
USED BY:    pos.payments, invoices.consumer, invoices.router_admin / router_customer, pos.reports

CONCURRENCY: every issuer holds the ORDER row lock (FOR UPDATE) before looking for an existing invoice, so the counter
and the consumer (or two consumer deliveries) serialise on the order: the second finds the first's invoice. The
numbering advisory lock is taken last, after the builder has checked the parts (a bad invoice never takes a number).
uq_invoices_order backs the rule.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import SalesChannel
from app.core.logging import get_logger
from app.modules.invoices.builder import InvoiceBuilder, InvoiceDirector
from app.modules.invoices.errors import InvoiceNotIssuedError
from app.modules.invoices.models import Invoice
from app.modules.invoices.numbering import fy_label, fy_start_year, invoice_number, next_seq
from app.modules.orders.models import Order, OrderItem
from app.modules.outlets.models import Outlet

log = get_logger()


async def db_now(session: AsyncSession) -> datetime:
    """The transaction's clock (now() is fixed for the whole transaction: = the rows' server defaults)."""
    now = await session.scalar(select(func.now()))
    assert now is not None  # noqa: S101 - now() is never NULL
    return now


async def invoice_of(session: AsyncSession, order_id: uuid.UUID) -> Invoice | None:
    """PERF: uq_invoices_order."""
    invoice: Invoice | None = await session.scalar(select(Invoice).where(Invoice.order_id == order_id))
    return invoice


async def _items(session: AsyncSession, order_id: uuid.UUID) -> list[OrderItem]:
    rows = await session.scalars(select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.line_no))
    return list(rows.all())


async def _issue(session: AsyncSession, order: Order, outlet: Outlet, builder: InvoiceBuilder) -> Invoice:
    builder.check()  # before the numbering lock: a mismatch never takes (or holds) a number
    now = await db_now(session)  # the transaction's clock = issued_at's default
    start = fy_start_year(now, outlet.timezone)
    financial_year = fy_label(start)
    seq = await next_seq(session, order.outlet_id, financial_year)  # LOCK (last): INVOICE_NUMBER (outlet, FY)
    invoice = builder.numbered(financial_year, seq, invoice_number(outlet.invoice_series, start, seq)).build()
    session.add(invoice)
    await session.flush()
    log.info(
        "invoice.issued",
        invoice_number=invoice.number,
        order_id=str(order.id),
        outlet_id=str(order.outlet_id),
        channel=order.channel,
    )
    return invoice


async def issue_counter_sale(session: AsyncSession, order: Order, tenders: Sequence[tuple[str, int]]) -> Invoice:
    """The caller holds the bill and ORDER row locks and has just made the bill PAID (tenders = captured payments)."""
    existing = await invoice_of(session, order.id)
    if existing is not None:
        return existing
    outlet = await session.get(Outlet, order.outlet_id)
    assert outlet is not None  # noqa: S101 - FK
    items = await _items(session, order.id)
    return await _issue(session, order, outlet, InvoiceDirector.counter_sale(order, items, outlet, tenders))


async def issue_if_delivered(session: AsyncSession, order_id: uuid.UUID) -> Invoice | None:
    """
    The consumer's step: lock the order; an ONLINE order that is DELIVERED gets its invoice (once). Anything else
    (not delivered, cancelled, a counter sale: invoiced when paid) -> None. Decided by the order's CURRENT row, not by
    the event (COMMUTATIVE): a duplicate or late delivery is harmless.
    """
    order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())  # LOCK 1: the order
    if order is None or order.channel != SalesChannel.ONLINE or order.status != OrderStatus.DELIVERED:
        return None
    existing = await invoice_of(session, order.id)
    if existing is not None:
        return existing
    outlet = await session.get(Outlet, order.outlet_id)
    assert outlet is not None  # noqa: S101 - FK
    items = await _items(session, order.id)
    return await _issue(session, order, outlet, InvoiceDirector.online_order(order, items, outlet))


# ---------------------------------------------------------------------- reads
async def outlet_invoices(
    session: AsyncSession, outlet_id: uuid.UUID, financial_year: str, *, before_seq: int | None, limit: int
) -> list[Invoice]:
    """Newest first, keyset on seq. PERF: uq_invoices_outlet_fy_seq (backward range scan)."""
    stmt = select(Invoice).where(Invoice.outlet_id == outlet_id, Invoice.financial_year == financial_year)
    if before_seq is not None:
        stmt = stmt.where(Invoice.seq < before_seq)
    rows = await session.scalars(stmt.order_by(Invoice.seq.desc()).limit(limit))
    return list(rows.all())


async def outlet_invoice(session: AsyncSession, outlet_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice:
    invoice = await session.get(Invoice, invoice_id)
    if invoice is None or invoice.outlet_id != outlet_id:
        raise InvoiceNotIssuedError("Invoice not found")  # another outlet's invoice: not found
    return invoice


async def customer_invoice(session: AsyncSession, customer_id: uuid.UUID, order_id: uuid.UUID) -> Invoice:
    """The customer's own order only (another customer's order: the same 404 as no invoice)."""
    owner = await session.scalar(select(Order.customer_id).where(Order.id == order_id))
    invoice = await invoice_of(session, order_id) if owner == customer_id else None
    if invoice is None:
        raise InvoiceNotIssuedError()
    return invoice
