"""
PURPOSE:    Closing a cashier's shift with the counted cash, and its reports (7c-2, D6, ADR 0032):
            - X-report: the shift's figures so far (an OPEN shift; recomputed on every read, nothing stored);
            - Z-report: the same figures FROZEN onto the shift row at close (never recomputed or rewritten), with the
              counted cash and the variance.
            Figures: bills by status, sales and GST of the shift's PAID bills, voids, tenders by method (count, amount,
            change), the drawer (float + cash kept + cash in - cash out + rider COD deposits (net of reversals) +
            counter COD handovers = expected, pos.drawer; counted - expected = variance) and the first / last invoice
            number. 9c-1: rider deposits and COD handovers are separate drawer lines, NOT sales and NOT collected_paise
            (that money belongs to online COD orders, invoiced at delivery), but they ARE expected in the drawer.
LAYER:      modules / pos (application + a pure report function)
DEPENDS ON: pos (service, models, errors), orders.models, invoices.models
USED BY:    pos.router_admin

RULES:
  - a shift closes only when none of its bills is OPEN or SENT-but-unpaid and none of its payments is PENDING
    (409 POS_SHIFT_NOT_CLEAR). HELD bills do not block: whoever resumes one takes it onto their own shift.
  - |variance| above POS_VARIANCE_REASON_PAISE needs a reason (422 POS_VARIANCE_REASON_REQUIRED).
  - your own shift with pos:operate; someone else's (an abandoned drawer) needs pos:shift_manage.
  - attribution: SALES belong to the shift that opened / resumed the bill (pos_bills.shift_id); TENDERS to the shift
    whose drawer took them (pos_payments.shift_id). A bill paid by a colleague shows its money in their drawer.
CONCURRENCY: the close locks the shift FOR UPDATE; a payment, a cash movement and a new bill lock it FOR SHARE
  (pos.service.my_shift): they finish before the close reads the figures, or wait and then find no open shift.
PERF: a report is 4 aggregate statements whatever the shift's size (ix_pos_bills_shift, ix_pos_payments_shift,
  ix_pos_cash_movements_shift, uq_invoices_order).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, select

from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.pos import BillStatus, CashMovementKind, PosPaymentStatus, ShiftStatus, Tender
from app.core.exceptions import ConflictError, NotFoundError
from app.modules.audit.decorator import audit_log
from app.modules.invoices.models import Invoice
from app.modules.invoices.service import db_now
from app.modules.orders.models import Order
from app.modules.pos.drawer import drawer_lines
from app.modules.pos.errors import ShiftNotClearError, VarianceReasonRequiredError
from app.modules.pos.models import PosBill, PosCashMovement, PosPayment, PosShift
from app.modules.pos.service import PosService


@dataclass(frozen=True, slots=True)
class ShiftFigures:
    """What the four aggregate statements return (the input of the pure report)."""

    bills: dict[str, int]  # status -> count, + "discounted"
    sales: dict[str, int]  # the PAID bills' order totals, + voided_after_send_paise
    tenders: dict[str, dict[str, int]]  # method -> count / amount_paise / change_paise (CAPTURED only)
    cash_in_paise: int
    cash_out_paise: int
    pending_payments: int
    invoices: dict[str, Any]  # count, first, last
    # 9c-1: COD cash into this drawer, each its own line (never sales, never cash in)
    rider_cash_deposit_paise: int = 0
    rider_cash_reversal_paise: int = 0
    cod_handover_paise: int = 0


def blockers(f: ShiftFigures) -> dict[str, int]:
    """What keeps the shift from closing (empty = it may close)."""
    found = {
        "open_bills": f.bills.get(BillStatus.OPEN.value, 0),
        "unpaid_sent_bills": f.bills.get(BillStatus.SENT.value, 0),
        "pending_payments": f.pending_payments,
    }
    return {k: v for k, v in found.items() if v}


def report(
    shift: PosShift,
    f: ShiftFigures,
    *,
    kind: str,
    as_of: datetime,
    counted_cash_paise: int | None = None,
    variance_reason: str | None = None,
    closed_by: uuid.UUID | None = None,
) -> dict[str, Any]:
    """
    The X / Z report as JSON (pure: the same figures give the same report; a unit test pins the arithmetic).
    expected cash = float + cash kept (amount, i.e. tendered - change) + cash in - cash out.
    """
    tenders = {
        t.value: {**{"count": 0, "amount_paise": 0, "change_paise": 0}, **f.tenders.get(t.value, {})} for t in Tender
    }
    cash_sales = tenders[Tender.CASH.value]["amount_paise"]
    lines = drawer_lines(
        shift.opening_float_paise,
        cash_sales,
        {
            CashMovementKind.CASH_IN.value: f.cash_in_paise,
            CashMovementKind.CASH_OUT.value: f.cash_out_paise,
            CashMovementKind.RIDER_CASH_DEPOSIT.value: f.rider_cash_deposit_paise,
            CashMovementKind.RIDER_CASH_REVERSAL.value: f.rider_cash_reversal_paise,
            CashMovementKind.COD_HANDOVER.value: f.cod_handover_paise,
        },
    )
    expected = lines["expected_cash_paise"]
    drawer: dict[str, Any] = {
        **lines,
        "rider_cash_deposits_paise": f.rider_cash_deposit_paise,
        "rider_cash_reversals_paise": f.rider_cash_reversal_paise,
        "counted_cash_paise": counted_cash_paise,
        "variance_paise": None if counted_cash_paise is None else counted_cash_paise - expected,
        "variance_reason": variance_reason,
    }
    return {
        "kind": kind,
        "shift_id": str(shift.id),
        "outlet_id": str(shift.outlet_id),
        "cashier_id": str(shift.cashier_id),
        "opened_at": shift.opened_at.isoformat(),
        "as_of": as_of.isoformat(),
        "closed_by": str(closed_by) if closed_by else None,
        "bills": {s.value: f.bills.get(s.value, 0) for s in BillStatus} | {"discounted": f.bills.get("discounted", 0)},
        "sales": f.sales,
        "tenders": tenders,
        "collected_paise": sum(t["amount_paise"] for t in tenders.values()),
        "drawer": drawer,
        "invoices": f.invoices,
    }


class PosShifts(PosService):
    """Shift close + X / Z reports at one outlet (see module docstring)."""

    async def _figures(self, shift_id: uuid.UUID) -> ShiftFigures:
        session = self.uow.session
        paid = PosBill.status == BillStatus.PAID.value
        bill_row = (
            await session.execute(  # PERF: ix_pos_bills_shift; orders / invoices by PK / uq_invoices_order
                select(
                    *[func.count().filter(PosBill.status == s.value).label(s.value) for s in BillStatus],
                    func.count().filter(and_(paid, PosBill.discount_bps > 0)).label("discounted"),
                    *[
                        func.coalesce(func.sum(getattr(Order, c)).filter(paid), 0).label(c)
                        for c in (
                            "items_subtotal_paise",
                            "item_discount_paise",
                            "packaging_fee_paise",
                            "taxable_paise",
                            "cgst_paise",
                            "sgst_paise",
                            "igst_paise",
                            "grand_total_paise",
                        )
                    ],
                    func.coalesce(
                        func.sum(Order.grand_total_paise).filter(PosBill.status == BillStatus.VOID.value), 0
                    ).label("voided_after_send_paise"),
                    func.count(Invoice.id).label("invoice_count"),
                    func.min(Invoice.number).label("first_invoice"),  # zero-padded, one series: text order = seq
                    func.max(Invoice.number).label("last_invoice"),
                )
                .select_from(PosBill)
                .outerjoin(Order, Order.id == PosBill.order_id)
                .outerjoin(Invoice, and_(Invoice.order_id == PosBill.order_id, paid))
                .where(PosBill.shift_id == shift_id)
            )
        ).one()
        m = bill_row._mapping
        tender_rows = (
            await session.execute(  # PERF: ix_pos_payments_shift
                select(
                    PosPayment.method,
                    PosPayment.status,
                    func.count(),
                    func.sum(PosPayment.amount_paise),
                    func.coalesce(func.sum(PosPayment.change_paise), 0),
                )
                .where(PosPayment.shift_id == shift_id)
                .group_by(PosPayment.method, PosPayment.status)
            )
        ).all()
        movements = dict(
            (
                await session.execute(  # PERF: ix_pos_cash_movements_shift
                    select(PosCashMovement.kind, func.sum(PosCashMovement.amount_paise))
                    .where(PosCashMovement.shift_id == shift_id)
                    .group_by(PosCashMovement.kind)
                )
            )
            .tuples()
            .all()
        )
        tenders: dict[str, dict[str, int]] = {}
        pending = 0
        for method, status, count, amount, change in tender_rows:
            if status == PosPaymentStatus.CAPTURED.value:
                tenders[method] = {"count": int(count), "amount_paise": int(amount), "change_paise": int(change)}
            elif status == PosPaymentStatus.PENDING.value:
                pending += int(count)
        sales_columns = (
            "items_subtotal_paise",
            "item_discount_paise",
            "packaging_fee_paise",
            "taxable_paise",
            "cgst_paise",
            "sgst_paise",
            "igst_paise",
            "grand_total_paise",
            "voided_after_send_paise",
        )
        return ShiftFigures(
            bills={s.value: int(m[s.value]) for s in BillStatus} | {"discounted": int(m["discounted"])},
            sales={c: int(m[c]) for c in sales_columns},
            tenders=tenders,
            cash_in_paise=int(movements.get(CashMovementKind.CASH_IN.value, 0) or 0),
            cash_out_paise=int(movements.get(CashMovementKind.CASH_OUT.value, 0) or 0),
            rider_cash_deposit_paise=int(movements.get(CashMovementKind.RIDER_CASH_DEPOSIT.value, 0) or 0),
            rider_cash_reversal_paise=int(movements.get(CashMovementKind.RIDER_CASH_REVERSAL.value, 0) or 0),
            cod_handover_paise=int(movements.get(CashMovementKind.COD_HANDOVER.value, 0) or 0),
            pending_payments=pending,
            invoices={
                "count": int(m["invoice_count"]),
                "first": m["first_invoice"],
                "last": m["last_invoice"],
            },
        )

    async def shift(self, outlet_id: uuid.UUID, shift_id: uuid.UUID, *, lock: bool = False) -> PosShift:
        stmt = (
            select(PosShift)
            .where(PosShift.id == shift_id, PosShift.outlet_id == outlet_id)
            .execution_options(populate_existing=True)
        )
        shift = await self.uow.session.scalar(stmt.with_for_update() if lock else stmt)
        if shift is None:
            raise NotFoundError("Shift not found")  # another outlet's shift: not found
        return shift

    async def shifts(self, outlet_id: uuid.UUID, status: ShiftStatus | None, limit: int) -> list[PosShift]:
        """Newest first. PERF: ix_pos_shifts_outlet (outlet_id, opened_at DESC)."""
        stmt = select(PosShift).where(PosShift.outlet_id == outlet_id)
        if status is not None:
            stmt = stmt.where(PosShift.status == status.value)
        rows = await self.uow.session.scalars(stmt.order_by(PosShift.opened_at.desc(), PosShift.id.desc()).limit(limit))
        return list(rows.all())

    async def report(self, outlet_id: uuid.UUID, shift_id: uuid.UUID) -> dict[str, Any]:
        """A CLOSED shift: its frozen Z-report. An OPEN one: the X-report now."""
        shift = await self.shift(outlet_id, shift_id)
        if shift.status == ShiftStatus.CLOSED and shift.z_report is not None:
            return shift.z_report
        now = await db_now(self.uow.session)
        return report(shift, await self._figures(shift.id), kind="X", as_of=now)

    @audit_log("pos.shift.close", entity="pos_shift", entity_arg="shift_id", snapshot="_snap_shift")
    async def close(
        self,
        *,
        outlet_id: uuid.UUID,
        shift_id: uuid.UUID,
        counted_cash_paise: int,
        variance_reason: str | None,
    ) -> PosShift:
        shift = await self.shift(outlet_id, shift_id, lock=True)  # LOCK: the shift (payments wait: FOR SHARE)
        if shift.cashier_id != self.actor.subject_id and not self.can(Permission.POS_SHIFT_MANAGE, outlet_id):
            raise NotFoundError("Shift not found")  # someone else's drawer: only with pos:shift_manage
        if shift.status == ShiftStatus.CLOSED:
            if shift.counted_cash_paise == counted_cash_paise:
                return shift  # a double tap: the same close
            raise ConflictError("This shift is already closed.")
        self._check_amount(counted_cash_paise)
        figures = await self._figures(shift.id)
        blocked = blockers(figures)
        if blocked:
            raise ShiftNotClearError(
                "The shift cannot close yet: " + ", ".join(f"{k}={v}" for k, v in sorted(blocked.items()))
            )
        now = await db_now(self.uow.session)
        z = report(
            shift,
            figures,
            kind="Z",
            as_of=now,
            counted_cash_paise=counted_cash_paise,
            variance_reason=variance_reason,
            closed_by=self.actor.subject_id,
        )
        variance = int(z["drawer"]["variance_paise"])
        if abs(variance) > self.settings.POS_VARIANCE_REASON_PAISE and not variance_reason:
            raise VarianceReasonRequiredError(f"The drawer is off by {variance} paise; give a reason.")
        shift.status = ShiftStatus.CLOSED.value
        shift.closed_at = now
        shift.closed_by = self.actor.subject_id
        shift.counted_cash_paise = counted_cash_paise
        shift.expected_cash_paise = int(z["drawer"]["expected_cash_paise"])
        shift.variance_paise = variance
        shift.variance_reason = variance_reason
        shift.z_report = z
        await self.uow.session.flush()
        await self.uow.session.refresh(shift)
        return shift
