"""
PURPOSE:    Gap-free invoice numbers per outlet per financial year (SPEC: "Postgres advisory locks: gap-free invoice
            numbers per outlet/FY"), and the financial-year arithmetic (April - March, in the outlet's time zone).
LAYER:      modules / invoices (persistence + pure helpers)
DEPENDS ON: core.locks (advisory_xact_lock, namespace INVOICE_NUMBER), invoices.models, outlets.models
USED BY:    invoices.service (issue)

HOW (ADR 0032, the same technique as KOT numbers, ADR 0029): pg_advisory_xact_lock(INVOICE_NUMBER, hash(outlet, FY))
-> SELECT max(seq) + 1 -> INSERT, all in the issuing transaction. The lock serialises every issuer of that (outlet,
FY): the till that takes a bill's last payment and the consumer invoicing a delivered online order. The max is read
AFTER the lock (READ COMMITTED: the previous holder's committed row is visible); a rolled-back transaction never
stored its number, so there is no gap (a sequence would leave one). uq_invoices_outlet_fy_seq is the backstop.
LOCK ORDER: the advisory lock is always the LAST lock an issuer takes (after the bill, the order, the wallet row).
FORMAT: `{series}/{FY}/{seq:06d}`, e.g. `BLR1/2627/000123`: at most 4 + 1 + 4 + 1 + 6 = 16 characters (the GST
limit), only letters, digits and `/`; up to 999,999 invoices per outlet per financial year.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.locks import AdvisoryNamespace, advisory_xact_lock
from app.modules.invoices.models import Invoice

MAX_SEQ = 999_999
FY_START_MONTH = 4  # April


def fy_start_year(moment: datetime, timezone: str) -> int:
    """The calendar year a financial year starts in: 31 March 2027 23:59 IST -> 2026; 1 April 2027 00:00 -> 2027."""
    local = moment.astimezone(ZoneInfo(timezone))
    return local.year if local.month >= FY_START_MONTH else local.year - 1


def fy_label(start_year: int) -> str:
    """2026 -> "2026-27" (stored, filtered on)."""
    return f"{start_year}-{(start_year + 1) % 100:02d}"


def fy_short(start_year: int) -> str:
    """2026 -> "2627" (printed in the number)."""
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def invoice_number(series: str, start_year: int, seq: int) -> str:
    if not 1 <= seq <= MAX_SEQ:
        raise ValueError(f"invoice seq {seq} out of range")
    number = f"{series}/{fy_short(start_year)}/{seq:06d}"
    if len(number) > 16:  # pragma: no cover - series is at most 4 characters (CHECK invoice_series_format)
        raise ValueError("invoice number longer than 16 characters")
    return number


class InvoiceSeriesExhaustedError(RuntimeError):
    """999,999 invoices in one financial year at one outlet: an operator must give the outlet a new series."""


async def next_seq(session: AsyncSession, outlet_id: uuid.UUID, financial_year: str) -> int:
    """The next seq for (outlet, FY). Call inside the issuing transaction and INSERT before committing."""
    await advisory_xact_lock(session, AdvisoryNamespace.INVOICE_NUMBER, f"invoice:{outlet_id}:{financial_year}")
    current = await session.scalar(  # PERF: backward probe of uq_invoices_outlet_fy_seq
        select(func.coalesce(func.max(Invoice.seq), 0)).where(
            Invoice.outlet_id == outlet_id, Invoice.financial_year == financial_year
        )
    )
    seq = int(current or 0) + 1
    if seq > MAX_SEQ:
        raise InvoiceSeriesExhaustedError(f"outlet {outlet_id} used every number of {financial_year}")
    return seq
