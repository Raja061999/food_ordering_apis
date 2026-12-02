"""
PURPOSE:    Gap-free KOT numbers per outlet per business day (SPEC: advisory-lock numbering): 1, 2, 3 ... restarting
            each local day of the outlet.
LAYER:      modules / kitchen (persistence)
DEPENDS ON: core.locks (advisory_xact_lock, namespace KOT_NUMBER), kitchen.models, outlets.models
USED BY:    kitchen.tickets (KOT creation)

HOW (ADR 0029): pg_advisory_xact_lock(KOT_NUMBER, hash(outlet, day)) -> SELECT max(kot_no) + 1 -> INSERT, all in the
creating transaction. The lock serialises every creator of that (outlet, day); the max is read AFTER the lock (READ
COMMITTED: a fresh snapshot per statement, so the previous holder's committed row is visible). A rolled-back
transaction never stored its number: no gap. A sequence would leave gaps on rollback; a counter row would be the
same lock with one more table. uq_kots_outlet_day_no is the backstop: a bug can fail loudly, never duplicate.
PERF: the max is a backward probe of uq_kots_outlet_day_no; the lock is held only until the creator commits.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.locks import AdvisoryNamespace, advisory_xact_lock
from app.modules.kitchen.models import Kot
from app.modules.outlets.models import Outlet


async def business_date(session: AsyncSession, outlet_id: uuid.UUID) -> date:
    """The outlet's local date now (DB clock, the outlet's IANA time zone)."""
    value = await session.scalar(
        select(cast(func.timezone(Outlet.timezone, func.now()), Date)).where(Outlet.id == outlet_id)
    )
    if value is None:  # pragma: no cover - FK: a KOT's outlet exists
        raise LookupError(f"outlet {outlet_id} not found")
    return value


async def next_kot_no(session: AsyncSession, outlet_id: uuid.UUID, day: date) -> int:
    """The next number for (outlet, day). Call inside the creating transaction and INSERT before committing."""
    await advisory_xact_lock(session, AdvisoryNamespace.KOT_NUMBER, f"kot:{outlet_id}:{day.isoformat()}")
    await session.flush()  # this transaction's own earlier tickets (several stations of one order) count too
    current = await session.scalar(
        select(func.coalesce(func.max(Kot.kot_no), 0)).where(Kot.outlet_id == outlet_id, Kot.business_date == day)
    )
    return int(current or 0) + 1
