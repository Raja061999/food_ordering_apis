"""
PURPOSE:    The POS bill commands (SPEC 1A item 13): AddItem, RemoveItem, ChangeQty, ApplyDiscount, HoldBill,
            ResumeBill, VoidBill, each with execute() -> what undo needs, and undo(params). Run by pos.service
            .PosService (the invoker: bill row lock, command_log row, audit row, one transaction).
LAYER:      modules / pos (domain + persistence)
DEPENDS ON: pos (models, states, errors), cart.pricing_loader (availability of an added line), orders (closing,
            states: a SENT bill's void), kitchen.tickets (its open tickets voided)
USED BY:    pos.service

RULES:
  - undo is LIFO: only the bill's most recent command that is not undone yet (pos.service picks it), and only if its
    own precondition still holds (the line it added is still there with its quantity, the bill is still HELD, ...);
    otherwise 409 COMMAND_NOT_UNDOABLE. A void is never undone (it may have cancelled an order).
  - a line number is never reused on a bill (`next_line_no`): RemoveItem's undo puts the SAME line back.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from sqlalchemy import delete, func, select

from app.common.static_data.commands import CommandKind
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.pos import HOLDS_AMOUNT, BillStatus
from app.core.config import Settings
from app.core.exceptions import AppError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.cart.pricing_loader import CartPricingLoader, UnknownVariantError
from app.modules.checkout.stock import stock_port
from app.modules.kitchen.errors import CommandNotUndoableError
from app.modules.kitchen.tickets import void_open_for_order
from app.modules.orders.closing import close_unfulfilled
from app.modules.orders.states import OrderStateMachine
from app.modules.pos.errors import BillHasPaymentsError, BillLimitError, DiscountLimitError
from app.modules.pos.models import PosBill, PosBillLine, PosPayment
from app.modules.pos.states import move, require_editable

VOID_REASON = "POS_VOID"


class ProductUnavailableError(AppError):
    code = ErrorCode.PRODUCT_UNAVAILABLE


@dataclass(frozen=True, slots=True)
class PosContext:
    uow: UnitOfWork
    settings: Settings
    bill: PosBill  # held FOR UPDATE by the invoker
    actor_id: uuid.UUID
    shift_id: uuid.UUID | None  # the actor's open shift at the bill's outlet (None: a manager without a drawer)


class PosCommand(ABC):
    """
    PATTERN:      Command.
    WHY:          A cashier's every change is an object: logged with exactly what it changed (who, before, after),
                  audited, listed, and UNDONE from that record ("remove what I just added"), while the router stays a
                  one-liner. Same shape as the kitchen's AssignChef / RevokeChef (7a); one invoker per area.
    HOW TO EXTEND: subclass with `kind` (a CommandKind member + the command_log CHECK in a migration), implement
                  execute() -> params and undo(params) -> params; override from_log() when the constructor needs more
                  than the bill; register it in COMMANDS.
    USED BY:      pos.service.PosService (run / undo_last)
    """

    kind: ClassVar[CommandKind]
    undoable: ClassVar[bool] = True

    @classmethod
    def from_log(cls, params: dict[str, Any]) -> PosCommand:
        return cls()

    @abstractmethod
    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        """Apply the change (the invoker flushes and commits)."""

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        raise CommandNotUndoableError(f"{self.kind} cannot be undone.")


async def _lines(ctx: PosContext) -> list[PosBillLine]:
    rows = await ctx.uow.session.scalars(
        select(PosBillLine).where(PosBillLine.bill_id == ctx.bill.id).order_by(PosBillLine.line_no)
    )
    return list(rows.all())


async def _line(ctx: PosContext, line_no: int) -> PosBillLine:
    line = await ctx.uow.session.get(PosBillLine, (ctx.bill.id, line_no))
    if line is None:
        raise NotFoundError("Bill line not found")
    return line


def _check_qty(ctx: PosContext, qty: int) -> None:
    if not 1 <= qty <= ctx.settings.POS_MAX_QTY:
        raise BillLimitError(f"A line's quantity is 1-{ctx.settings.POS_MAX_QTY}.")


class AddItem(PosCommand):
    kind = CommandKind.ADD_ITEM

    def __init__(self, variant_id: uuid.UUID | None = None, qty: int = 1) -> None:
        self.variant_id, self.qty = variant_id, qty

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        require_editable(ctx.bill)
        assert self.variant_id is not None  # noqa: S101 - built by the router
        try:  # today's availability at THIS outlet (the cart's rule: overrides, publish state, combo parts)
            ((line_input,), _) = await CartPricingLoader(ctx.uow.session, ctx.settings).lines(
                ctx.bill.outlet_id, [(self.variant_id, self.qty)]
            )
        except UnknownVariantError:
            raise NotFoundError("Variant not found") from None
        if not line_input.available:
            raise ProductUnavailableError(f"This item cannot be sold here ({line_input.unavailable_reason}).")
        lines = await _lines(ctx)
        same = next((ln for ln in lines if ln.variant_id == self.variant_id), None)
        if same is not None:  # quantities add up, like a cart
            before = same.qty
            _check_qty(ctx, before + self.qty)
            same.qty = before + self.qty
            line_no = same.line_no
        else:
            if len(lines) >= ctx.settings.POS_MAX_BILL_LINES:
                raise BillLimitError(f"A bill has at most {ctx.settings.POS_MAX_BILL_LINES} lines.")
            _check_qty(ctx, self.qty)
            before = 0
            line_no = ctx.bill.next_line_no
            ctx.bill.next_line_no = line_no + 1
            ctx.uow.session.add(
                PosBillLine(bill_id=ctx.bill.id, line_no=line_no, variant_id=self.variant_id, qty=self.qty)
            )
        return {
            "line_no": line_no,
            "variant_id": str(self.variant_id),
            "qty_before": before,
            "qty_after": before + self.qty,
        }

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        require_editable(ctx.bill)
        line = await ctx.uow.session.get(PosBillLine, (ctx.bill.id, params["line_no"]))
        if line is None or line.qty != params["qty_after"]:
            raise CommandNotUndoableError("The line changed since; this add can no longer be undone.")
        if params["qty_before"] == 0:
            await ctx.uow.session.delete(line)
        else:
            line.qty = params["qty_before"]
        return {"line_no": params["line_no"], "qty_before": params["qty_after"], "qty_after": params["qty_before"]}


class RemoveItem(PosCommand):
    kind = CommandKind.REMOVE_ITEM

    def __init__(self, line_no: int = 0) -> None:
        self.line_no = line_no

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        require_editable(ctx.bill)
        line = await _line(ctx, self.line_no)
        params = {"line_no": line.line_no, "variant_id": str(line.variant_id), "qty": line.qty}
        await ctx.uow.session.execute(
            delete(PosBillLine).where(PosBillLine.bill_id == ctx.bill.id, PosBillLine.line_no == line.line_no)
        )
        ctx.uow.session.expunge(line)
        return params

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        require_editable(ctx.bill)
        if await ctx.uow.session.get(PosBillLine, (ctx.bill.id, params["line_no"])) is not None:
            raise CommandNotUndoableError("That line is back already.")  # pragma: no cover - line numbers never reused
        ctx.uow.session.add(
            PosBillLine(
                bill_id=ctx.bill.id,
                line_no=params["line_no"],
                variant_id=uuid.UUID(params["variant_id"]),
                qty=params["qty"],
            )
        )
        return {"line_no": params["line_no"], "restored_qty": params["qty"]}


class ChangeQty(PosCommand):
    kind = CommandKind.CHANGE_QTY

    def __init__(self, line_no: int = 0, qty: int = 1) -> None:
        self.line_no, self.qty = line_no, qty

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        require_editable(ctx.bill)
        _check_qty(ctx, self.qty)
        line = await _line(ctx, self.line_no)
        before = line.qty
        line.qty = self.qty
        return {"line_no": line.line_no, "qty_before": before, "qty_after": self.qty}

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        require_editable(ctx.bill)
        line = await ctx.uow.session.get(PosBillLine, (ctx.bill.id, params["line_no"]))
        if line is None or line.qty != params["qty_after"]:
            raise CommandNotUndoableError("The line changed since; this change can no longer be undone.")
        line.qty = params["qty_before"]
        return {"line_no": params["line_no"], "qty_before": params["qty_after"], "qty_after": params["qty_before"]}


class ApplyDiscount(PosCommand):
    """A percentage off the whole bill (0 = remove). The route needs pos:discount; the cap is POS_MAX_DISCOUNT_BPS."""

    kind = CommandKind.APPLY_DISCOUNT

    def __init__(self, percent_bps: int = 0) -> None:
        self.percent_bps = percent_bps

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        require_editable(ctx.bill)
        if self.percent_bps > ctx.settings.POS_MAX_DISCOUNT_BPS:
            raise DiscountLimitError(f"At most {ctx.settings.POS_MAX_DISCOUNT_BPS} bps (basis points) off a bill.")
        before, by_before = ctx.bill.discount_bps, ctx.bill.discount_by
        ctx.bill.discount_bps = self.percent_bps
        ctx.bill.discount_by = ctx.actor_id if self.percent_bps else None
        return {
            "bps_before": before,
            "bps_after": self.percent_bps,
            "by_before": str(by_before) if by_before else None,
        }

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        require_editable(ctx.bill)
        if ctx.bill.discount_bps != params["bps_after"]:
            raise CommandNotUndoableError("The discount changed since.")  # pragma: no cover - LIFO keeps it
        ctx.bill.discount_bps = params["bps_before"]
        ctx.bill.discount_by = uuid.UUID(params["by_before"]) if params["by_before"] else None
        return {"bps_before": params["bps_after"], "bps_after": params["bps_before"]}


class HoldBill(PosCommand):
    """Park the bill (the customer steps aside); any cashier with an open shift may resume it."""

    kind = CommandKind.HOLD_BILL

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        move(ctx.bill, BillStatus.HELD)
        return {"shift_id": str(ctx.bill.shift_id)}

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        if ctx.bill.status != BillStatus.HELD:
            raise CommandNotUndoableError(f"The bill is {ctx.bill.status}.")  # pragma: no cover - LIFO keeps it
        move(ctx.bill, BillStatus.OPEN)
        return {}


class ResumeBill(PosCommand):
    """Back to OPEN, on the RESUMING cashier's shift (whoever finishes the sale owns it in their Z-report)."""

    kind = CommandKind.RESUME_BILL

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        before = ctx.bill.shift_id
        move(ctx.bill, BillStatus.OPEN)
        if ctx.shift_id is not None:
            ctx.bill.shift_id = ctx.shift_id
        return {"shift_before": str(before), "shift_after": str(ctx.bill.shift_id)}

    async def undo(self, ctx: PosContext, params: dict[str, Any]) -> dict[str, Any]:
        require_editable(ctx.bill)
        move(ctx.bill, BillStatus.HELD)
        ctx.bill.shift_id = uuid.UUID(params["shift_before"])
        return {}


class VoidBill(PosCommand):
    """
    Cancel the sale (the route needs pos:void). OPEN / HELD: final. SENT with no captured or pending payment (D4;
    checked under the bill lock that every payment takes too, so no payment can slip in): its order is
    cancelled through the ONE closing path (lock order: bill -> order -> its tickets -> stock -> coupon) and its open
    kitchen tickets are voided. Never undone.
    """

    kind = CommandKind.VOID_BILL
    undoable = False

    def __init__(self, reason: str = "") -> None:
        self.reason = reason

    async def execute(self, ctx: PosContext) -> dict[str, Any]:
        bill = ctx.bill
        cancelled_order = None
        if bill.status == BillStatus.SENT and await ctx.uow.session.scalar(  # 7c-2, D4: no void after payment
            select(func.count())
            .select_from(PosPayment)
            .where(PosPayment.bill_id == bill.id, PosPayment.status.in_([s.value for s in HOLDS_AMOUNT]))
        ):
            raise BillHasPaymentsError("Cancel the pending UPI payment first; a captured payment is a refund.")
        if bill.status == BillStatus.SENT and bill.order_id is not None:
            machine = OrderStateMachine(ctx.uow.session, ctx.settings)
            locked = await machine.lock(bill.order_id)
            assert locked is not None  # noqa: S101 - FK
            if locked.order.status in (OrderStatus.CONFIRMED, OrderStatus.PREPARING):
                await void_open_for_order(ctx.uow, locked.order.id, f"bill voided: {self.reason}")
                await close_unfulfilled(
                    ctx.uow,
                    ctx.settings,
                    machine,
                    locked.order,
                    OrderStatus.CANCELLED,
                    stock=stock_port(),
                    actor_type="ADMIN",
                    actor_id=ctx.actor_id,
                    reason=VOID_REASON,
                )
                cancelled_order = str(locked.order.id)
            elif locked.order.status != OrderStatus.CANCELLED:
                raise CommandNotUndoableError(  # READY / DELIVERED: the food is made; not a void any more
                    f"The order is {locked.order.status}; it can no longer be voided."
                )
        before = bill.status
        move(bill, BillStatus.VOID, self.reason)
        return {"status_before": before, "reason": self.reason, "cancelled_order": cancelled_order}


COMMANDS: dict[CommandKind, type[PosCommand]] = {
    c.kind: c for c in (AddItem, RemoveItem, ChangeQty, ApplyDiscount, HoldBill, ResumeBill, VoidBill)
}
