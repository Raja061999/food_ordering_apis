"""
PURPOSE:    The POS use cases (7c-1, ADR 0031): cashier shifts (open with a float, cash in / out), counter bills (open,
            list, view priced), the bill commands (run + LIFO undo: the invoker) and "send to kitchen" (the bill
            becomes a POS order, born CONFIRMED, through OrderDirector.build_pos_order; OrderConfirmed -> the 7a KOT
            consumer).
            Every write is audited (@audit_log: the audit row, the change and the command_log row commit together).
            7c-2: payments live in pos.payments, the shift close and the X / Z reports in pos.shifts (subclasses).
LAYER:      modules / pos (application)
DEPENDS ON: pos (models, commands, pricing, states, errors), orders (builder, events), kitchen.models (command_log),
            audit, cart.schemas (PricingOut)
USED BY:    pos.router_admin

CONCURRENCY:
  - every bill change locks the bill row first (FOR UPDATE): two terminals editing one bill serialise; an optional
    `expected_version` turns a stale screen into 409 STALE_VERSION.
  - send: bill -> stock rows (8a: the ingredient hold, item-id order) -> (new order row) ; a sent bill's void: bill ->
    order -> its tickets -> stock hold -> stock rows -> coupon. Nothing takes an order and then a bill (7a's staff
    cancel refuses POS orders), so no cycle.
  - one OPEN shift per cashier per outlet: the partial UNIQUE index decides a double "open" (409, never two).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.static_data.commands import POS_COMMANDS, CommandKind
from app.common.static_data.inventory import HOLD_KEY_POS
from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.pos import BillStatus, CashMovementKind, Fulfilment, ManualCashKind
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.cart.schemas import PricingOut
from app.modules.checkout.stock import StockLine, StockUnavailableError, stock_port
from app.modules.inventory.errors import OutOfStockError
from app.modules.kitchen.errors import CommandNotUndoableError
from app.modules.kitchen.models import CommandLog
from app.modules.orders.builder import OrderDirector
from app.modules.orders.events import order_confirmed
from app.modules.orders.models import Order
from app.modules.outlets.models import Outlet
from app.modules.pos.commands import COMMANDS, PosCommand, PosContext, VoidBill
from app.modules.pos.drawer import drawer_of, open_shift_of
from app.modules.pos.errors import (
    BillBlockedError,
    BillEmptyError,
    BillLimitError,
    InvalidBillTransitionError,
    ShiftAlreadyOpenError,
    ShiftRequiredError,
    StaleBillError,
)
from app.modules.pos.models import PosBill, PosBillLine, PosCashMovement, PosShift
from app.modules.pos.pricing import PricedBill, price_bill
from app.modules.pos.states import move, require_editable
from app.modules.rbac.effective import EffectivePermissions

TARGET = "pos_bill"


class PosService:
    """POS use cases at one outlet (see module docstring)."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, permissions: EffectivePermissions
    ) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor
        self.permissions = permissions

    # ------------------------------------------------------------------ snapshots (audit)
    async def _snap_shift(self, shift_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(PosShift, shift_id, populate_existing=True)
        return None if row is None else {"status": row.status, "opening_float_paise": row.opening_float_paise}

    async def _snap_bill(self, bill_id: uuid.UUID) -> dict[str, Any] | None:
        bill = await self.uow.session.get(PosBill, bill_id, populate_existing=True)
        if bill is None:
            return None
        lines = await self.uow.session.scalar(select(func.count()).where(PosBillLine.bill_id == bill_id))
        return {
            "status": bill.status,
            "version": bill.version,
            "discount_bps": bill.discount_bps,
            "lines": int(lines or 0),
            "order_id": bill.order_id,
        }

    # ------------------------------------------------------------------ shifts
    async def my_shift(self, outlet_id: uuid.UUID, *, share: bool = False) -> PosShift | None:
        """The caller's OPEN shift here (pos.drawer.open_shift_of; `share` = FOR SHARE for writes into the drawer)."""
        return await open_shift_of(self.uow.session, outlet_id, self.actor.subject_id, share=share)

    async def _require_shift(self, outlet_id: uuid.UUID, *, share: bool = False) -> PosShift:
        shift = await self.my_shift(outlet_id, share=share)
        if shift is None:
            raise ShiftRequiredError()
        return shift

    @audit_log("pos.shift.open", entity="pos_shift", entity_arg=None, snapshot="_snap_shift")
    async def open_shift(self, *, outlet_id: uuid.UUID, opening_float_paise: int) -> PosShift:
        self._check_amount(opening_float_paise)
        outlet = await self.uow.session.get(Outlet, outlet_id)
        if outlet is None or outlet.deleted_at is not None:
            raise NotFoundError("Outlet not found")
        shift = PosShift(outlet_id=outlet_id, cashier_id=self.actor.subject_id, opening_float_paise=opening_float_paise)
        self.uow.session.add(shift)
        try:
            async with self.uow.session.begin_nested():  # a savepoint: the UNIQUE refusal keeps the transaction
                await self.uow.session.flush()
        except IntegrityError:
            raise ShiftAlreadyOpenError() from None  # uq_pos_shifts_open: one open shift per cashier per outlet
        await self.uow.session.refresh(shift)
        return shift

    def _check_amount(self, amount_paise: int) -> None:
        if amount_paise > self.settings.POS_MAX_FLOAT_PAISE:
            raise BillLimitError(f"At most {self.settings.POS_MAX_FLOAT_PAISE} paise per float / cash movement.")

    async def drawer(self, shift: PosShift) -> dict[str, int]:
        """Expected cash so far (pos.drawer: ONE formula, also the X / Z report's and the COD flows')."""
        return await drawer_of(self.uow.session, shift)

    @audit_log("pos.shift.cash", entity="pos_shift", entity_arg="shift_id", snapshot="_snap_shift")
    async def cash(
        self, *, outlet_id: uuid.UUID, shift_id: uuid.UUID, kind: CashMovementKind, amount_paise: int, reason: str
    ) -> PosShift:
        if kind.value not in ManualCashKind.__members__:  # 9c-1: the COD kinds are written by their own flows only
            raise InvalidInputError("Only CASH_IN / CASH_OUT can be recorded by hand.")
        self._check_amount(amount_paise)
        shift = await self._require_shift(outlet_id, share=True)
        if shift.id != shift_id:
            raise NotFoundError("Shift not found")  # only into YOUR open drawer
        if kind is CashMovementKind.CASH_OUT:
            drawer = await self.drawer(shift)
            if amount_paise > drawer["expected_cash_paise"]:
                raise InvalidBillTransitionError("More than the drawer holds.")
        self.uow.session.add(
            PosCashMovement(
                shift_id=shift.id, kind=kind, amount_paise=amount_paise, reason=reason, actor_id=self.actor.subject_id
            )
        )
        await self.uow.session.flush()
        return shift

    # ------------------------------------------------------------------ bills: reads
    async def bills(self, outlet_id: uuid.UUID, statuses: Sequence[BillStatus]) -> list[PosBill]:
        """PERF: ix_pos_bills_outlet_live (partial: OPEN / HELD) for the default view."""
        rows = await self.uow.session.scalars(
            select(PosBill)
            .where(PosBill.outlet_id == outlet_id, PosBill.status.in_([s.value for s in statuses]))
            .order_by(PosBill.created_at, PosBill.id)
            .limit(200)
        )
        return list(rows.all())

    async def bill(self, outlet_id: uuid.UUID, bill_id: uuid.UUID) -> PosBill:
        bill = await self.uow.session.scalar(
            select(PosBill)
            .where(PosBill.id == bill_id, PosBill.outlet_id == outlet_id)
            .execution_options(populate_existing=True)
        )
        if bill is None:
            raise NotFoundError("Bill not found")  # another outlet's bill: not found
        return bill

    async def lines(self, bill_id: uuid.UUID) -> list[PosBillLine]:
        rows = await self.uow.session.scalars(
            select(PosBillLine).where(PosBillLine.bill_id == bill_id).order_by(PosBillLine.line_no)
        )
        return list(rows.all())

    async def priced(self, bill: PosBill) -> tuple[list[PosBillLine], PricedBill]:
        lines = await self.lines(bill.id)
        return lines, await price_bill(self.uow.session, self.settings, bill, lines)

    async def _locked(self, outlet_id: uuid.UUID, bill_id: uuid.UUID, expected_version: int | None) -> PosBill:
        bill = await self.uow.session.scalar(
            select(PosBill)
            .where(PosBill.id == bill_id, PosBill.outlet_id == outlet_id)
            .with_for_update()  # LOCK 1: the bill
            .execution_options(populate_existing=True)
        )
        if bill is None:
            raise NotFoundError("Bill not found")
        if expected_version is not None and bill.version != expected_version:
            raise StaleBillError(f"The bill is at version {bill.version}; reload it and retry.")
        return bill

    # ------------------------------------------------------------------ bills: writes
    @audit_log("pos.bill.open", entity="pos_bill", entity_arg=None, snapshot="_snap_bill")
    async def open_bill(
        self, *, outlet_id: uuid.UUID, fulfilment: Fulfilment, table_no: str | None, customer_name: str | None
    ) -> PosBill:
        shift = await self._require_shift(outlet_id, share=True)
        bill = PosBill(
            outlet_id=outlet_id,
            shift_id=shift.id,
            opened_by=self.actor.subject_id,
            fulfilment=fulfilment,
            table_no=table_no,
            customer_name=customer_name,
        )
        self.uow.session.add(bill)
        await self.uow.session.flush()
        await self.uow.session.refresh(bill)
        return bill

    @audit_log("pos.bill.command", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def run(
        self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, command: PosCommand, expected_version: int | None
    ) -> tuple[PosBill, CommandLog]:
        """The invoker: lock -> execute -> flush (ORM version CAS) -> command_log row (+ audit by the decorator)."""
        bill = await self._locked(outlet_id, bill_id, expected_version)
        shift = await self.my_shift(outlet_id)
        if shift is None and not isinstance(command, VoidBill):
            raise ShiftRequiredError()  # a manager without a drawer may still void (the route needs pos:void)
        ctx = PosContext(self.uow, self.settings, bill, self.actor.subject_id, shift.id if shift else None)
        params = await command.execute(ctx)
        _touch(bill)
        await self.uow.session.flush()
        await self.uow.session.refresh(bill)
        return bill, await self._log(command.kind, bill, params, undoes=None)

    @audit_log("pos.bill.undo", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def undo_last(
        self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, expected_version: int | None
    ) -> tuple[PosBill, CommandLog]:
        """
        LIFO: the bill's newest command that is neither an undo nor undone. Command ids are UUIDv7 made under the bill
        lock, so id order IS command order (created_at is the transaction's start time, not the lock order).
        """
        bill = await self._locked(outlet_id, bill_id, expected_version)
        undone = select(CommandLog.undoes_id).where(CommandLog.undoes_id.is_not(None)).scalar_subquery()
        last = await self.uow.session.scalar(
            select(CommandLog)
            .where(
                CommandLog.target_type == TARGET,
                CommandLog.target_id == bill.id,
                CommandLog.undoes_id.is_(None),
                CommandLog.id.not_in(undone),
            )
            .order_by(CommandLog.id.desc())
            .limit(1)
        )
        if last is None:
            raise CommandNotUndoableError("Nothing to undo on this bill.")
        command_class = COMMANDS[CommandKind(last.kind)]
        if not command_class.undoable:
            raise CommandNotUndoableError(f"{last.kind} cannot be undone.")
        shift = await self.my_shift(outlet_id)
        ctx = PosContext(self.uow, self.settings, bill, self.actor.subject_id, shift.id if shift else None)
        params = await command_class.from_log(last.params).undo(ctx, last.params)
        _touch(bill)
        await self.uow.session.flush()
        await self.uow.session.refresh(bill)
        return bill, await self._log(CommandKind(last.kind), bill, params, undoes=last.id)

    async def _log(
        self, kind: CommandKind, bill: PosBill, params: dict[str, Any], *, undoes: uuid.UUID | None
    ) -> CommandLog:
        assert kind in POS_COMMANDS  # noqa: S101 - a programming error
        row = CommandLog(
            kind=kind,
            outlet_id=bill.outlet_id,
            target_type=TARGET,
            target_id=bill.id,
            actor_id=self.actor.subject_id,
            params={**params, "bill_version": bill.version},
            undoes_id=undoes,
        )
        self.uow.session.add(row)
        try:
            async with self.uow.session.begin_nested():
                await self.uow.session.flush()
        except IntegrityError:
            raise CommandNotUndoableError("This command was already undone.") from None  # uq_command_log_undoes
        await self.uow.session.refresh(row)
        return row

    async def history(self, outlet_id: uuid.UUID, bill_id: uuid.UUID) -> list[CommandLog]:
        """PERF: ix_command_log_target."""
        await self.bill(outlet_id, bill_id)
        rows = await self.uow.session.scalars(
            select(CommandLog)
            .where(CommandLog.target_type == TARGET, CommandLog.target_id == bill_id)
            .order_by(CommandLog.id)
        )
        return list(rows.all())

    # ------------------------------------------------------------------ send to kitchen
    @audit_log("pos.bill.send", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def send(self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, expected_version: int | None) -> PosBill:
        """
        OPEN -> SENT: the bill becomes a POS order (CONFIRMED; OrderConfirmed -> KOTs per station, 7a). A bill already
        SENT answers its order again (a double tap is not a second order: uq_orders_pos_bill backs it up).
        """
        bill = await self._locked(outlet_id, bill_id, expected_version)
        if bill.status == BillStatus.SENT:
            return bill
        require_editable(bill)
        await self._require_shift(outlet_id)
        lines, priced = await self.priced(bill)
        if not lines:
            raise BillEmptyError()
        pricing = PricingOut.of(priced.breakdown).model_dump(mode="json")
        if not pricing["checkout_ready"]:
            raise BillBlockedError(
                "The bill cannot be sent: " + ", ".join(i["code"] for i in pricing["blocking_issues"]),
                errors=None,
            )
        assert priced.outlet_gstin is not None and priced.outlet_state is not None  # noqa: S101 - checkout_ready
        held = [
            StockLine(uuid.UUID(str(ln["variant_id"])), int(ln["qty"])) for ln in pricing["lines"] if ln["available"]
        ]
        try:  # 8a: hold the ingredients (LOCK: stock rows, after the bill); a void releases it, cooking consumes it
            await stock_port().reserve(self.uow.session, HOLD_KEY_POS.format(bill_id=bill.id), bill.outlet_id, held)
        except StockUnavailableError:
            raise OutOfStockError("Not enough stock for this bill; remove or change a line.") from None
        order, items, log = OrderDirector.build_pos_order(
            uuid7(),
            outlet={"id": bill.outlet_id, "gstin": priced.outlet_gstin, "state": priced.outlet_state},
            pricing=pricing,
            bill_id=bill.id,
            fulfilment=Fulfilment(bill.fulfilment),
            table_no=bill.table_no,
            cashier_id=self.actor.subject_id,
            customer_name=bill.customer_name,
        )
        self.uow.session.add(order)
        await self.uow.session.flush()
        self.uow.session.add_all([*items, log])
        await self.uow.session.flush()
        self.uow.add_event(order_confirmed(order, items))  # the KOT consumer creates the tickets (7a)
        move(bill, BillStatus.SENT)
        bill.order_id = order.id
        await self.uow.session.flush()
        await self.uow.session.refresh(bill)
        return bill

    def can(self, permission: Permission, outlet_id: uuid.UUID) -> bool:
        return self.permissions.allows(permission, str(outlet_id))


def _touch(bill: PosBill) -> None:
    """
    Every command bumps the BILL's version, also one that only changed a line (merging an add, a quantity): the
    version is the bill's, so a stale screen's expected_version catches line changes too (found by the two-terminal
    test: line-only changes left the version unchanged).
    """
    bill.updated_at = func.now()


async def order_of(uow: UnitOfWork, bill: PosBill) -> Order | None:
    return None if bill.order_id is None else await uow.session.get(Order, bill.order_id)
