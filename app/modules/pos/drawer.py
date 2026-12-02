"""
PURPOSE:    The cash drawer's arithmetic and lookups, shared by the cashier's live drawer (PosService.drawer), the X / Z
            report (pos.shifts) and the COD cash flows that put money into / take it out of a drawer (9c-1:
            delivery.cash deposits and reversals, orders.outlet counter handovers).
LAYER:      modules / pos (domain + small reads)
DEPENDS ON: pos.models, static_data.pos
USED BY:    pos.service, pos.shifts, delivery.cash, orders.outlet

THE FORMULA (one place):
    expected = float + cash sales (tendered - change) + CASH_IN - CASH_OUT
             + RIDER_CASH_DEPOSIT - RIDER_CASH_REVERSAL + COD_HANDOVER
Rider deposits and counter COD handovers are their OWN lines: never sales (that money was a COD order's, already
invoiced at delivery), never "cash in", but they are in the drawer, so they are in the expected cash.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.pos import CashMovementKind, PosPaymentStatus, ShiftStatus, Tender
from app.modules.pos.models import PosCashMovement, PosPayment, PosShift

K = CashMovementKind


def drawer_lines(opening_float_paise: int, cash_sales_paise: int, movements: Mapping[str, int]) -> dict[str, int]:
    """The drawer's lines and expected cash from the movement totals by kind (PURE: unit-tested)."""
    m = {k: int(movements.get(k.value, 0) or 0) for k in K}
    rider = m[K.RIDER_CASH_DEPOSIT] - m[K.RIDER_CASH_REVERSAL]
    return {
        "opening_float_paise": opening_float_paise,
        "cash_sales_paise": cash_sales_paise,
        "cash_in_paise": m[K.CASH_IN],
        "cash_out_paise": m[K.CASH_OUT],
        "rider_cash_paise": rider,
        "cod_handover_paise": m[K.COD_HANDOVER],
        "expected_cash_paise": opening_float_paise
        + cash_sales_paise
        + m[K.CASH_IN]
        - m[K.CASH_OUT]
        + rider
        + m[K.COD_HANDOVER],
    }


async def movement_totals(session: AsyncSession, shift_id: uuid.UUID) -> dict[str, int]:
    """Sum per movement kind of one shift. PERF: ix_pos_cash_movements_shift."""
    rows = (
        await session.execute(
            select(PosCashMovement.kind, func.coalesce(func.sum(PosCashMovement.amount_paise), 0))
            .where(PosCashMovement.shift_id == shift_id)
            .group_by(PosCashMovement.kind)
        )
    ).tuples()
    return {kind: int(total) for kind, total in rows.all()}


async def drawer_of(session: AsyncSession, shift: PosShift) -> dict[str, int]:
    """The live drawer of a shift (2 statements). PERF: ix_pos_payments_shift, ix_pos_cash_movements_shift."""
    cash_sales = await session.scalar(
        select(func.coalesce(func.sum(PosPayment.amount_paise), 0)).where(
            PosPayment.shift_id == shift.id,
            PosPayment.method == Tender.CASH.value,
            PosPayment.status == PosPaymentStatus.CAPTURED.value,
        )
    )
    return drawer_lines(shift.opening_float_paise, int(cash_sales or 0), await movement_totals(session, shift.id))


async def open_shift_of(
    session: AsyncSession, outlet_id: uuid.UUID, cashier_id: uuid.UUID, *, share: bool = False
) -> PosShift | None:
    """
    The cashier's OPEN shift at the outlet. PERF: uq_pos_shifts_open (partial, probe). `share`: FOR SHARE, for writes
    that add money to the drawer: a concurrent close (FOR UPDATE) waits for them, or they wait for it and then find no
    OPEN shift (READ COMMITTED re-checks the row) -> None.
    """
    stmt = select(PosShift).where(
        PosShift.outlet_id == outlet_id,
        PosShift.cashier_id == cashier_id,
        PosShift.status == ShiftStatus.OPEN.value,
    )
    if share:
        stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
    shift: PosShift | None = await session.scalar(stmt)
    return shift


async def lock_shift_shared(session: AsyncSession, shift_id: uuid.UUID) -> PosShift | None:
    """A given shift FOR SHARE (a reversal into the deposit's own drawer): the caller checks it is still OPEN."""
    shift: PosShift | None = await session.scalar(
        select(PosShift)
        .where(PosShift.id == shift_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    return shift
