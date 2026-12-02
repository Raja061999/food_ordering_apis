"""
PURPOSE:    POS admin endpoints. 7c-1: shifts (open, current, cash in / out), bills (open, list, view), the bill
            commands (add / change / remove a line, discount, hold, resume, void, undo, history) and "send to kitchen".
            7c-2: payments on a sent bill (cash / card / UPI / wallet, split; UPI check / cancel; the wallet code),
            shift close with the counted cash, shift list, X / Z report.
LAYER:      modules / pos (HTTP)
DEPENDS ON: pos (service, commands, schemas), rbac.dependencies, api.docs
USED BY:    app.api.admin_app

RULE: every route is checked at the outlet's scope (`outlet_param="outlet_id"`): a cashier of outlet A cannot see or
      touch outlet B's bills; an id of another outlet is "not found". Discounts need `pos:discount`, voids `pos:void`.
      Payments and closing YOUR shift need `pos:operate`; closing someone else's `pos:shift_manage`; reports
      `pos:z_report`.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.common.static_data.pos import LIVE_BILLS, BillStatus, CashMovementKind, ShiftStatus
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.kitchen.schemas import CommandOut
from app.modules.pos.commands import (
    AddItem,
    ApplyDiscount,
    ChangeQty,
    HoldBill,
    PosCommand,
    RemoveItem,
    ResumeBill,
    VoidBill,
)
from app.modules.pos.models import PosBill
from app.modules.pos.payments import PosPayments
from app.modules.pos.schemas import (
    ActionIn,
    AddItemIn,
    BillOpenIn,
    BillOut,
    BillPaymentsOut,
    BillSummaryOut,
    CashIn,
    DiscountIn,
    PaymentIn,
    QtyIn,
    ShiftCloseIn,
    ShiftOpenIn,
    ShiftOut,
    ShiftReportOut,
    ShiftSummaryOut,
    VoidIn,
    WalletCodeIn,
    WalletCodeOut,
)
from app.modules.pos.service import PosService
from app.modules.pos.shifts import PosShifts
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets/{outlet_id}/pos")
TAG = "Admin - POS"
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.STALE_VERSION)
EDIT = (*WRITE, E.POS_SHIFT_REQUIRED, E.POS_BILL_NOT_EDITABLE)
CASHIERS = "Cashiers and managers of this outlet (or head office)"
MANAGERS = "Outlet managers (or a cashier granted the permission)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> PosService:
    return PosService(uow, request.state.container, access.principal, access.permissions)


async def _bill_out(service: PosService, bill: PosBill) -> dict[str, Any]:
    lines, priced = await service.priced(bill)
    return BillOut.view(bill, lines, priced).model_dump(mode="json")


async def _command(
    request: Request,
    uow: UnitOfWork,
    access: AdminAccess,
    outlet_id: uuid.UUID,
    bill_id: uuid.UUID,
    command: PosCommand,
    expected_version: int | None,
    message: str,
) -> dict[str, Any]:
    service = _service(request, uow, access)
    bill, _ = await service.run(
        outlet_id=outlet_id, bill_id=bill_id, command=command, expected_version=expected_version
    )
    return ok(await _bill_out(service, bill), message=message)


# ================================================================ shifts
@router.post(
    "/shifts",
    status_code=201,
    tags=[TAG],
    summary="Open my shift",
    description=describe(
        "Opens the calling cashier's drawer at this outlet with its opening float. Bills need an open shift.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="One open shift per cashier per outlet (409 POS_SHIFT_ALREADY_OPEN; a partial UNIQUE index decides a "
        "double tap). Close it with `POST /shifts/{shift_id}/close` (counted cash, Z-report).",
        side_effects="audit `pos.shift.open`.",
    ),
    operation_id="admin_pos_shift_open",
    response_model=Envelope[ShiftOut],
    responses=responses_for(*WRITE, E.POS_SHIFT_ALREADY_OPEN),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def open_shift(
    outlet_id: uuid.UUID, body: ShiftOpenIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Open my shift."""
    service = _service(request, uow, access)
    shift = await service.open_shift(outlet_id=outlet_id, opening_float_paise=body.opening_float_paise)
    return ok(ShiftOut.of(shift, await service.drawer(shift)).model_dump(mode="json"), message="Shift open")


@router.get(
    "/shifts/current",
    tags=[TAG],
    summary="My open shift",
    description=describe(
        "The calling cashier's open shift here with the expected drawer cash; `data` is null without one.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
    ),
    operation_id="admin_pos_shift_current",
    response_model=Envelope[ShiftOut | None],
    responses=responses_for(*READ),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def current_shift(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """My open shift."""
    service = _service(request, uow, access)
    shift = await service.my_shift(outlet_id)
    return ok(None if shift is None else ShiftOut.of(shift, await service.drawer(shift)).model_dump(mode="json"))


@router.post(
    "/shifts/{shift_id}/cash",
    tags=[TAG],
    summary="Cash in / out of my drawer",
    description=describe(
        "Records cash put into or taken out of the drawer outside a sale (petty cash, a float top-up, a bank drop).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="Only into YOUR open shift; CASH_OUT never more than the drawer is expected to hold (409).",
        side_effects="audit `pos.shift.cash`.",
    ),
    operation_id="admin_pos_shift_cash",
    response_model=Envelope[ShiftOut],
    responses=responses_for(*WRITE, E.POS_SHIFT_REQUIRED, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def cash(
    outlet_id: uuid.UUID, shift_id: uuid.UUID, body: CashIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Cash in / out."""
    service = _service(request, uow, access)
    shift = await service.cash(
        outlet_id=outlet_id,
        shift_id=shift_id,
        kind=CashMovementKind(body.kind.value),
        amount_paise=body.amount_paise,
        reason=body.reason,
    )
    return ok(ShiftOut.of(shift, await service.drawer(shift)).model_dump(mode="json"))


# ================================================================ bills
@router.post(
    "/bills",
    status_code=201,
    tags=[TAG],
    summary="Open a bill",
    description=describe(
        "A new counter bill on the caller's open shift: TAKEAWAY (packaging charged) or DINE_IN (a table number).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects="audit `pos.bill.open`.",
    ),
    operation_id="admin_pos_bill_open",
    response_model=Envelope[BillOut],
    responses=responses_for(*WRITE, E.POS_SHIFT_REQUIRED),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def open_bill(
    outlet_id: uuid.UUID, body: BillOpenIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Open a bill."""
    service = _service(request, uow, access)
    bill = await service.open_bill(
        outlet_id=outlet_id, fulfilment=body.fulfilment, table_no=body.table_no, customer_name=body.customer_name
    )
    return ok(await _bill_out(service, bill), message="Bill open")


@router.get(
    "/bills",
    tags=[TAG],
    summary="Bills of this outlet",
    description=describe(
        "Oldest first. Default: the live ones (OPEN + HELD): the counter screen and the held-bills list.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="`status` repeatable (OPEN / HELD / SENT / VOID); at most 200.",
    ),
    operation_id="admin_pos_bills_list",
    response_model=Envelope[list[BillSummaryOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def list_bills(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: Annotated[list[BillStatus] | None, Query()] = None,
) -> dict[str, Any]:
    """List bills."""
    rows = await _service(request, uow, access).bills(outlet_id, status or sorted(LIVE_BILLS))
    return ok([BillSummaryOut.of(b).model_dump(mode="json") for b in rows])


@router.get(
    "/bills/{bill_id}",
    tags=[TAG],
    summary="One bill, priced",
    description=describe(
        "The bill with its lines and today's price (the same engine as online orders: GST per line, the discount "
        "allocated across lines; a counter sale has no delivery fee, packaging only for TAKEAWAY).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
    ),
    operation_id="admin_pos_bill_get",
    response_model=Envelope[BillOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def get_bill(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """One bill."""
    service = _service(request, uow, access)
    return ok(await _bill_out(service, await service.bill(outlet_id, bill_id)))


COMMAND_SIDE = "audit `pos.bill.command`; a command_log row (undoable unless noted)."


@router.post(
    "/bills/{bill_id}/items",
    tags=[TAG],
    summary="Add an item",
    description=describe(
        "AddItem command: a variant on the bill (the same variant again adds up). Refused when it cannot be sold at "
        "this outlet right now (409 PRODUCT_UNAVAILABLE: sold out, unpublished, a combo part missing).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="OPEN bills only; your open shift; at most POS_MAX_BILL_LINES lines and POS_MAX_QTY per line (422).",
        side_effects=COMMAND_SIDE,
    ),
    operation_id="admin_pos_bill_add",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.PRODUCT_UNAVAILABLE, E.POS_BILL_LIMIT),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def add_item(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: AddItemIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Add an item."""
    command = AddItem(body.variant_id, body.qty)
    return await _command(request, uow, access, outlet_id, bill_id, command, body.expected_version, "Item added")


@router.patch(
    "/bills/{bill_id}/items/{line_no}",
    tags=[TAG],
    summary="Change a line's quantity",
    description=describe(
        "ChangeQty command.", who=CASHIERS, permission=Perm.POS_OPERATE, scope="outlet", side_effects=COMMAND_SIDE
    ),
    operation_id="admin_pos_bill_qty",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.POS_BILL_LIMIT),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def change_qty(
    outlet_id: uuid.UUID,
    bill_id: uuid.UUID,
    line_no: int,
    body: QtyIn,
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Change quantity."""
    command = ChangeQty(line_no, body.qty)
    return await _command(request, uow, access, outlet_id, bill_id, command, body.expected_version, "Quantity changed")


@router.delete(
    "/bills/{bill_id}/items/{line_no}",
    tags=[TAG],
    summary="Remove a line",
    description=describe(
        "RemoveItem command (undo puts the same line back).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects=COMMAND_SIDE,
    ),
    operation_id="admin_pos_bill_remove",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def remove_item(
    outlet_id: uuid.UUID,
    bill_id: uuid.UUID,
    line_no: int,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Remove a line."""
    command = RemoveItem(line_no)
    return await _command(request, uow, access, outlet_id, bill_id, command, expected_version, "Line removed")


@router.put(
    "/bills/{bill_id}/discount",
    tags=[TAG],
    summary="Discount the bill",
    description=describe(
        "ApplyDiscount command: a percentage off the whole bill (basis points: 1000 = 10 %; 0 removes it), allocated "
        "across the lines; GST is computed after it.",
        who="Cashiers with the discount permission, managers",
        permission=Perm.POS_DISCOUNT,
        scope="outlet",
        rules="At most POS_MAX_DISCOUNT_BPS (default 2000 = 20 %; above: 403 POS_DISCOUNT_LIMIT).",
        side_effects=COMMAND_SIDE,
    ),
    operation_id="admin_pos_bill_discount",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.POS_DISCOUNT_LIMIT),
)
@require_permissions(Perm.POS_DISCOUNT, outlet_param="outlet_id")
async def discount(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: DiscountIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Discount."""
    command = ApplyDiscount(body.percent_bps)
    return await _command(request, uow, access, outlet_id, bill_id, command, body.expected_version, "Discount set")


@router.post(
    "/bills/{bill_id}/hold",
    tags=[TAG],
    summary="Hold the bill",
    description=describe(
        "HoldBill command: park it (OPEN -> HELD).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects=COMMAND_SIDE,
    ),
    operation_id="admin_pos_bill_hold",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def hold(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: ActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Hold."""
    return await _command(request, uow, access, outlet_id, bill_id, HoldBill(), body.expected_version, "Bill held")


@router.post(
    "/bills/{bill_id}/resume",
    tags=[TAG],
    summary="Resume a held bill",
    description=describe(
        "ResumeBill command: HELD -> OPEN, moved to the RESUMING cashier's shift (whoever finishes the sale owns it).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects=COMMAND_SIDE,
    ),
    operation_id="admin_pos_bill_resume",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.INVALID_STATE_TRANSITION),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def resume(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: ActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Resume."""
    return await _command(request, uow, access, outlet_id, bill_id, ResumeBill(), body.expected_version, "Resumed")


@router.post(
    "/bills/{bill_id}/void",
    tags=[TAG],
    summary="Void the bill",
    description=describe(
        "VoidBill command (NOT undoable). A bill already sent to the kitchen with no payment: its order is cancelled "
        "and its open kitchen tickets voided; once the food is READY it can no longer be voided (409). A bill with a "
        "captured or pending payment: 409 POS_BILL_HAS_PAYMENTS (cancel the pending UPI; a captured one is a refund).",
        who=MANAGERS,
        permission=Perm.POS_VOID,
        scope="outlet",
        side_effects="audit `pos.bill.command`; a command_log row; a sent bill: OrderCancelled + KotVoided events.",
    ),
    operation_id="admin_pos_bill_void",
    response_model=Envelope[BillOut],
    responses=responses_for(
        *WRITE, E.INVALID_STATE_TRANSITION, E.COMMAND_NOT_UNDOABLE, E.ORDER_BUSY, E.POS_BILL_HAS_PAYMENTS
    ),
)
@require_permissions(Perm.POS_VOID, outlet_param="outlet_id")
async def void(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: VoidIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Void."""
    command = VoidBill(body.reason)
    return await _command(request, uow, access, outlet_id, bill_id, command, body.expected_version, "Bill voided")


@router.post(
    "/bills/{bill_id}/undo",
    tags=[TAG],
    summary="Undo the last change",
    description=describe(
        "Undoes the bill's most recent command that is not undone yet (LIFO; repeat to go further back). A void is "
        "never undone; an undo whose change is no longer what the bill shows -> 409 COMMAND_NOT_UNDOABLE.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects="audit `pos.bill.undo`; a command_log row pointing at the undone command.",
    ),
    operation_id="admin_pos_bill_undo",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.COMMAND_NOT_UNDOABLE),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def undo(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: ActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Undo."""
    service = _service(request, uow, access)
    bill, _ = await service.undo_last(outlet_id=outlet_id, bill_id=bill_id, expected_version=body.expected_version)
    return ok(await _bill_out(service, bill), message="Undone")


@router.get(
    "/bills/{bill_id}/commands",
    tags=[TAG],
    summary="A bill's command history",
    description=describe(
        "Every command run on the bill, oldest first, with what it changed (and the undos).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
    ),
    operation_id="admin_pos_bill_commands",
    response_model=Envelope[list[CommandOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def commands(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Command history."""
    rows = await _service(request, uow, access).history(outlet_id, bill_id)
    return ok([CommandOut.of(r).model_dump(mode="json") for r in rows])


@router.post(
    "/bills/{bill_id}/send",
    tags=[TAG],
    summary="Send to the kitchen",
    description=describe(
        "The bill becomes a POS order (born CONFIRMED: no accept step), priced now with the same engine; the kitchen "
        "worker creates its tickets per station from OrderConfirmed (7a). Then take payment: `POST "
        "/bills/{bill_id}/payments`.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="OPEN with at least one line (422 POS_BILL_EMPTY); nothing blocking (422 POS_BILL_BLOCKED, e.g. an "
        "item sold out since it was added). Not enough ingredients in stock for the bill (8a): 409 OUT_OF_STOCK. "
        "Sending again answers the same bill / order (never a second order).",
        side_effects="audit `pos.bill.send`; the ingredients held (8a: consumed when cooking starts); the order + "
        "its lines + status log; outbox OrderConfirmed.",
    ),
    operation_id="admin_pos_bill_send",
    response_model=Envelope[BillOut],
    responses=responses_for(*EDIT, E.POS_BILL_EMPTY, E.POS_BILL_BLOCKED, E.OUT_OF_STOCK),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def send(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: ActionIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Send to the kitchen."""
    service = _service(request, uow, access)
    bill = await service.send(outlet_id=outlet_id, bill_id=bill_id, expected_version=body.expected_version)
    return ok(await _bill_out(service, bill), message="Sent to the kitchen")


# ================================================================ 7c-2: payments
def _payments(request: Request, uow: UnitOfWork, access: AdminAccess) -> PosPayments:
    return PosPayments(uow, request.state.container, access.principal, access.permissions)


PAY = (*WRITE, E.POS_SHIFT_REQUIRED, E.POS_BILL_NOT_PAYABLE)


@router.get(
    "/bills/{bill_id}/payments",
    tags=[TAG],
    summary="A bill's payments",
    description=describe(
        "What the sent bill owes and what was taken: grand total, captured, pending (a UPI QR out), due, change "
        "given, every tender, and the invoice number once PAID.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
    ),
    operation_id="admin_pos_bill_payments",
    response_model=Envelope[BillPaymentsOut],
    responses=responses_for(*READ, E.NOT_FOUND, E.POS_BILL_NOT_PAYABLE),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def bill_payments(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """A bill's payments."""
    view = await _payments(request, uow, access).view(outlet_id, bill_id)
    return ok(BillPaymentsOut.of(view).model_dump(mode="json"))


@router.post(
    "/bills/{bill_id}/payments",
    tags=[TAG],
    summary="Take a payment",
    description=describe(
        "One tender on a SENT bill; repeat to split (e.g. part WALLET, the rest CASH). When the captured tenders "
        "reach the grand total the bill is PAID, the order CAPTURED (method: the tender, or SPLIT) and the GST "
        "invoice issued in the same transaction.\n\n"
        "- **CASH**: `tendered_paise` (default: the amount); change only on the tender that settles the bill.\n"
        "- **CARD**: `reference` = the terminal's approval code (never the card number: 12+ digits are refused).\n"
        "- **UPI**: answers PENDING with `pay_url` (the QR); then `.../check` (or cancel) once the customer paid.\n"
        "- **WALLET**: first `.../payments/wallet-code` (the customer gets a code for exactly this amount), then "
        "this call with `phone`, `amount_paise` and `code`.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="Your open shift (the money goes in your drawer). `amount_paise` at most what is due (422 "
        "POS_OVERPAYMENT; a pending UPI holds its amount). `client_key` per tap: the same key again answers the same "
        "payment (a different method / amount with it: 409 IDEMPOTENCY_KEY_REUSED). One pending UPI per bill (409 "
        "POS_PAYMENT_PENDING).",
        side_effects="audit `pos.payment.take`; a pos_payments row; WALLET: an ORDER_PAYMENT ledger entry; UPI: a "
        "gateway intent; when settled: the bill PAID, the order CAPTURED, an invoice (gap-free number).",
    ),
    operation_id="admin_pos_bill_pay",
    response_model=Envelope[BillPaymentsOut],
    responses=responses_for(
        *PAY,
        E.POS_OVERPAYMENT,
        E.POS_PAYMENT_PENDING,
        E.IDEMPOTENCY_KEY_REUSED,
        E.OTP_INVALID,
        E.OTP_EXPIRED,
        E.OTP_ATTEMPTS_EXCEEDED,
        E.INSUFFICIENT_WALLET_BALANCE,
        E.WALLET_BUSY,
        E.PAYMENT_GATEWAY_UNAVAILABLE,
    ),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def pay(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: PaymentIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Take a payment."""
    view = await _payments(request, uow, access).pay(outlet_id=outlet_id, bill_id=bill_id, request=body.request())
    message = "Paid" if view.bill.status == BillStatus.PAID else "Payment recorded"
    return ok(BillPaymentsOut.of(view).model_dump(mode="json"), message=message)


@router.post(
    "/bills/{bill_id}/payments/wallet-code",
    tags=[TAG],
    summary="Send the customer a wallet code",
    description=describe(
        "Texts the customer a one-time code that approves a wallet payment of exactly `amount_paise` on this bill "
        "(the SMS names the amount and the outlet). The customer reads it out; the cashier sends it with the WALLET "
        "payment.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="A SENT bill; the amount at most what is due. The same answer whether or not the phone has an account "
        "(throttled per phone: 429 with Retry-After).",
        side_effects="audit `pos.payment.wallet_code`; an OTP row; an SMS after commit.",
    ),
    operation_id="admin_pos_bill_wallet_code",
    response_model=Envelope[WalletCodeOut],
    responses=responses_for(*WRITE, E.POS_BILL_NOT_PAYABLE, E.POS_OVERPAYMENT, E.SERVICE_UNAVAILABLE),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def wallet_code(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, body: WalletCodeIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Send the wallet code."""
    sent = await _payments(request, uow, access).wallet_code(
        outlet_id=outlet_id, bill_id=bill_id, phone=body.phone, amount_paise=body.amount_paise
    )
    out = WalletCodeOut(sent_to=sent.sent_to, expires_in_s=sent.expires_in_s, resend_after_s=sent.resend_after_s)
    return ok(out.model_dump(mode="json"), message="Code sent")


@router.post(
    "/bills/{bill_id}/payments/{payment_id}/check",
    tags=[TAG],
    summary="Check a pending UPI payment",
    description=describe(
        "Asks the gateway about a PENDING UPI payment: paid -> CAPTURED (and the bill PAID if that settles it); "
        "declined / expired -> FAILED (its amount is free again). A payment no longer pending is answered as is.",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects="audit `pos.payment.check`; when settled: as for a payment.",
    ),
    operation_id="admin_pos_payment_check",
    response_model=Envelope[BillPaymentsOut],
    responses=responses_for(*WRITE, E.PAYMENT_GATEWAY_UNAVAILABLE),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def check_payment(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, payment_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Check a UPI payment."""
    view = await _payments(request, uow, access).check(outlet_id=outlet_id, bill_id=bill_id, payment_id=payment_id)
    return ok(BillPaymentsOut.of(view).model_dump(mode="json"))


@router.post(
    "/bills/{bill_id}/payments/{payment_id}/cancel",
    tags=[TAG],
    summary="Cancel a pending UPI payment",
    description=describe(
        "Withdraws the QR (voided at the gateway). If the customer paid meanwhile, the gateway says so and the "
        "payment counts instead (look at its status in the answer).",
        who=CASHIERS,
        permission=Perm.POS_OPERATE,
        scope="outlet",
        side_effects="audit `pos.payment.cancel`.",
    ),
    operation_id="admin_pos_payment_cancel",
    response_model=Envelope[BillPaymentsOut],
    responses=responses_for(*WRITE, E.PAYMENT_GATEWAY_UNAVAILABLE),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def cancel_payment(
    outlet_id: uuid.UUID, bill_id: uuid.UUID, payment_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Cancel a UPI payment."""
    view = await _payments(request, uow, access).cancel(outlet_id=outlet_id, bill_id=bill_id, payment_id=payment_id)
    return ok(BillPaymentsOut.of(view).model_dump(mode="json"))


# ================================================================ 7c-2: shift close + reports
def _shifts(request: Request, uow: UnitOfWork, access: AdminAccess) -> PosShifts:
    return PosShifts(uow, request.state.container, access.principal, access.permissions)


@router.post(
    "/shifts/{shift_id}/close",
    tags=[TAG],
    summary="Close a shift",
    description=describe(
        "Closes the drawer with the cash counted in it. Expected cash = float + cash sales (kept: tendered - change) "
        "+ cash in - cash out; variance = counted - expected. The Z-report is frozen onto the shift.",
        who="The shift's cashier; for someone else's shift, a manager with pos:shift_manage",
        permission=Perm.POS_OPERATE,
        scope="outlet",
        rules="No OPEN bill, no sent-but-unpaid bill and no pending UPI payment on the shift (409 "
        "POS_SHIFT_NOT_CLEAR; HELD bills do not block). |variance| above POS_VARIANCE_REASON_PAISE needs "
        "`variance_reason` (422). Closing again with the same count answers the same shift.",
        side_effects="audit `pos.shift.close`; the shift CLOSED with its counted cash, variance and Z-report.",
    ),
    operation_id="admin_pos_shift_close",
    response_model=Envelope[ShiftOut],
    responses=responses_for(
        *WRITE, E.POS_SHIFT_NOT_CLEAR, E.POS_VARIANCE_REASON_REQUIRED, E.CONFLICT, E.POS_BILL_LIMIT
    ),
)
@require_permissions(Perm.POS_OPERATE, outlet_param="outlet_id")
async def close_shift(
    outlet_id: uuid.UUID, shift_id: uuid.UUID, body: ShiftCloseIn, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Close a shift."""
    service = _shifts(request, uow, access)
    shift = await service.close(
        outlet_id=outlet_id,
        shift_id=shift_id,
        counted_cash_paise=body.counted_cash_paise,
        variance_reason=body.variance_reason,
    )
    return ok(ShiftOut.of(shift, await service.drawer(shift)).model_dump(mode="json"), message="Shift closed")


@router.get(
    "/shifts",
    tags=[TAG],
    summary="Shifts of this outlet",
    description=describe(
        "Newest first: who, when, open / closed and the variance. Open a shift's report with "
        "`GET /shifts/{shift_id}/report`.",
        who="Cashiers and managers of this outlet (or head office)",
        permission=Perm.POS_Z_REPORT,
        scope="outlet",
        rules="`status` OPEN or CLOSED (default: both); at most `limit` (default 50, max 200).",
    ),
    operation_id="admin_pos_shifts_list",
    response_model=Envelope[list[ShiftSummaryOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.POS_Z_REPORT, outlet_param="outlet_id")
async def list_shifts(
    outlet_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status: ShiftStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """List shifts."""
    rows = await _shifts(request, uow, access).shifts(outlet_id, status, limit)
    return ok([ShiftSummaryOut.of(s).model_dump(mode="json") for s in rows])


@router.get(
    "/shifts/{shift_id}/report",
    tags=[TAG],
    summary="X / Z report of a shift",
    description=describe(
        "An OPEN shift: the X-report as of now (recomputed each time). A CLOSED shift: its Z-report, frozen at close "
        "(never recomputed). Bills by status, the paid bills' sales and GST, voids, tenders by method with change, "
        "the drawer reconciliation and the first / last invoice number.",
        who="Cashiers and managers of this outlet (or head office)",
        permission=Perm.POS_Z_REPORT,
        scope="outlet",
        rules="Sales belong to the shift of the bill; tenders to the drawer that took them.",
        notes="**Query cost:** 4 aggregate statements whatever the shift's size.",
    ),
    operation_id="admin_pos_shift_report",
    response_model=Envelope[ShiftReportOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.POS_Z_REPORT, outlet_param="outlet_id")
async def shift_report(
    outlet_id: uuid.UUID, shift_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """X / Z report."""
    data = await _shifts(request, uow, access).report(outlet_id, shift_id)
    return ok(ShiftReportOut.model_validate(data).model_dump(mode="json"))
