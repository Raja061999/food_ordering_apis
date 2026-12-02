"""
PURPOSE:    Paying a sent POS bill at the counter (7c-2, ADR 0032): split payment over CASH (with change), CARD (an
            external terminal's approval reference), UPI (the payment gateway, mock now: a QR that stays PENDING
            until the gateway says CAPTURED) and WALLET (after the customer's one-time code). When the captured
            payments reach the order's grand total the bill becomes PAID, the order CAPTURED (method: the one tender,
            or SPLIT) and the GST invoice is issued, all in that payment's transaction.
LAYER:      modules / pos (application)
DEPENDS ON: pos (service, models, states, errors), invoices.service, wallet.ledger, auth.otp, payments.dependencies
            (the guarded gateway), customers.models
USED BY:    pos.router_admin

RULES:
  - a payment goes on a SENT bill only (send first: the order exists, the kitchen has it); a PAID bill takes none.
  - CAPTURED + PENDING never exceed the grand total (checked under the bill row lock: a PENDING UPI payment holds its
    amount while its QR is out); only CASH may hand over more, and only on the payment that settles the bill.
  - one client key per bill (uq_pos_payments_bill_key): a double tap answers the same payment; the same key with a
    different method / amount -> 409 IDEMPOTENCY_KEY_REUSED.
  - one PENDING UPI payment per bill (uq_pos_payments_pending).
  - WALLET: the customer's code is bound to (bill, amount) and says so in the SMS: it approves that payment only.
  - no reversal of a captured payment here (D4): a refund goes through the refund workflow (later phase).
LOCK ORDER (CONCURRENCY.md): bill -> shift (FOR SHARE: a close waits) -> order -> payments (under the bill lock) ->
  the customer's wallet row -> the INVOICE_NUMBER advisory lock (last). The same order as a void (bill -> order ...).
SECURITY: card numbers are never accepted (the reference refuses 12+ consecutive digits); phones are masked in logs;
  the code is never logged; an unknown phone gets the same answer as a known one (no wallet lookup by guessing).
"""

from __future__ import annotations

import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.common.ids import uuid7
from app.common.static_data.auth import OtpPurpose
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.pos import BillStatus, PosPaymentStatus, Tender
from app.common.static_data.wallet import EntryKind
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.security.errors import OtpInvalidError
from app.core.security.hashing import mask_identifier
from app.modules.audit.decorator import audit_log
from app.modules.auth.otp import OtpDispatch, OtpService
from app.modules.customers.models import Customer
from app.modules.invoices.models import Invoice
from app.modules.invoices.service import invoice_of, issue_counter_sale
from app.modules.orders.models import Order
from app.modules.outlets.models import Outlet
from app.modules.payments.capture import apply_capture
from app.modules.payments.dependencies import payment_gateway
from app.modules.payments.gateway import (
    GatewayStatus,
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.modules.pos.errors import (
    BillNotPayableError,
    GatewayDownError,
    OverpaymentError,
    PaymentPendingError,
)
from app.modules.pos.models import PosBill, PosPayment
from app.modules.pos.service import PosService
from app.modules.pos.states import move
from app.modules.wallet.ledger import Ledger

log = get_logger()
PAN_LIKE = re.compile(r"\d{12,}")  # a card number (PAN) is 12-19 digits: never stored as a "reference"


class IdempotencyKeyReusedError(ConflictError):
    code = ErrorCode.IDEMPOTENCY_KEY_REUSED


@dataclass(frozen=True, slots=True)
class TenderRequest:
    method: Tender
    client_key: str
    amount_paise: int | None = None  # None = everything still due
    tendered_paise: int | None = None  # CASH: what the customer handed over (default: the amount)
    reference: str | None = None  # CARD: the terminal's approval code
    phone: str | None = None  # WALLET: the customer's phone (the code was sent there)
    code: str | None = None  # WALLET: the code the customer read out


@dataclass(frozen=True, slots=True)
class Totals:
    grand_total_paise: int
    captured_paise: int
    pending_paise: int

    @property
    def due_paise(self) -> int:
        """What a NEW payment may still cover (a pending QR holds its amount)."""
        return self.grand_total_paise - self.captured_paise - self.pending_paise

    @property
    def settled(self) -> bool:
        return self.captured_paise == self.grand_total_paise


@dataclass(frozen=True, slots=True)
class PaymentView:
    bill: PosBill
    order: Order
    payments: list[PosPayment]
    totals: Totals
    invoice: Invoice | None


@dataclass(slots=True)
class TenderContext:
    service: PosPayments
    bill: PosBill  # held FOR UPDATE
    order: Order  # held FOR UPDATE
    totals: Totals
    customer_id: uuid.UUID | None  # WALLET: the verified customer


def totals_of(order: Order, payments: Sequence[PosPayment]) -> Totals:
    captured = sum(p.amount_paise for p in payments if p.status == PosPaymentStatus.CAPTURED)
    pending = sum(p.amount_paise for p in payments if p.status == PosPaymentStatus.PENDING)
    return Totals(order.grand_total_paise, captured, pending)


def order_method(payments: Sequence[PosPayment]) -> PaymentMethod:
    """The order's payment_method once PAID: the one tender used, or SPLIT."""
    methods = {p.method for p in payments if p.status == PosPaymentStatus.CAPTURED}
    return PaymentMethod(methods.pop()) if len(methods) == 1 else PaymentMethod.SPLIT


def wallet_binding(bill_id: uuid.UUID, amount_paise: int) -> str:
    return f"bill:{bill_id}:amount:{amount_paise}"


def rupees(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


# ====================================================================== tenders (Strategy)
class TenderStrategy(ABC):
    """
    PATTERN:      Strategy.
    WHY:          Four ways to take money with different rules (change for cash, a reference for card, an asynchronous
                  gateway for UPI, a ledger debit after the customer's code for wallet) behind ONE step of the payment
                  use case: the invoker (PosPayments.pay) locks, checks the amount against what is due, inserts the row
                  and settles the bill; only "how this tender is taken" differs.
    HOW TO EXTEND: a new tender (a meal voucher, a gift card) = a Tender value + a subclass registered in TENDERS (+ the
                  CHECK on pos_payments.method and the order's payment_method in a migration).
    USED BY:      PosPayments.pay (via TENDERS).
    """

    method: ClassVar[Tender]

    @abstractmethod
    async def take(self, ctx: TenderContext, payment: PosPayment, request: TenderRequest) -> None:
        """Fill the tender's columns and its status (CAPTURED, or PENDING for UPI). Raise to refuse."""


class CashTender(TenderStrategy):
    method = Tender.CASH

    async def take(self, ctx: TenderContext, payment: PosPayment, request: TenderRequest) -> None:
        tendered = request.tendered_paise if request.tendered_paise is not None else payment.amount_paise
        if tendered < payment.amount_paise:
            raise InvalidInputError("The cash handed over is less than the amount.")
        if tendered > payment.amount_paise and payment.amount_paise != ctx.totals.due_paise:
            raise InvalidInputError("Change is given only on the payment that settles the bill.")
        if tendered > ctx.service.settings.POS_MAX_TENDER_PAISE:
            raise InvalidInputError(f"At most {ctx.service.settings.POS_MAX_TENDER_PAISE} paise per tender.")
        payment.tendered_paise = tendered
        payment.change_paise = tendered - payment.amount_paise
        payment.status = PosPaymentStatus.CAPTURED


class CardTender(TenderStrategy):
    method = Tender.CARD

    async def take(self, ctx: TenderContext, payment: PosPayment, request: TenderRequest) -> None:
        if not request.reference:
            raise InvalidInputError("A card payment needs the terminal's approval reference.")
        if PAN_LIKE.search(request.reference):
            raise InvalidInputError("Enter the terminal's approval code, never the card number.")
        payment.reference = request.reference
        payment.status = PosPaymentStatus.CAPTURED


class UpiTender(TenderStrategy):
    """The gateway's intent IS the QR (key `pos:<payment id>`: a retried create gets the same intent)."""

    method = Tender.UPI

    async def take(self, ctx: TenderContext, payment: PosPayment, request: TenderRequest) -> None:
        if ctx.totals.pending_paise:
            raise PaymentPendingError()  # one QR out at a time (uq_pos_payments_pending backs it)
        try:
            handle = await payment_gateway(ctx.service.container).create_intent(
                f"pos:{payment.id}", payment.amount_paise
            )
        except (PaymentGatewayUnavailableError, PaymentGatewayRejectedError) as exc:
            raise GatewayDownError("The UPI provider is unavailable; take another tender or retry.") from exc
        payment.reference = handle.ref
        payment.pay_url = handle.pay_url
        payment.status = (
            PosPaymentStatus.CAPTURED if handle.status is GatewayStatus.CAPTURED else PosPaymentStatus.PENDING
        )


class WalletTender(TenderStrategy):
    """One ORDER_PAYMENT ledger entry (key `pos:<payment id>`), the customer's wallet row locked last but one."""

    method = Tender.WALLET

    async def take(self, ctx: TenderContext, payment: PosPayment, request: TenderRequest) -> None:
        assert ctx.customer_id is not None  # noqa: S101 - pay() verified the code first
        session = ctx.service.uow.session
        posted = await Ledger(session, ctx.service.settings).post(  # LOCK: the customer's wallet row
            EntryKind.ORDER_PAYMENT,
            ctx.customer_id,
            -payment.amount_paise,
            key=f"pos:{payment.id}",
            reference_type="pos_payment",
            reference_id=payment.id,
            actor_type="ADMIN",
            actor_id=ctx.service.actor.subject_id,
        )
        # the ledger bounded ITS lock wait (SET LOCAL lock_timeout); the numbering lock that may follow is not its
        await session.execute(text("RESET lock_timeout"))
        payment.customer_id = ctx.customer_id
        payment.ledger_entry_id = posted.entry_id
        payment.status = PosPaymentStatus.CAPTURED
        if ctx.order.customer_id is None:
            ctx.order.customer_id = ctx.customer_id  # the walk-in is now known: a later refund knows whose wallet


TENDERS: dict[Tender, TenderStrategy] = {t.method: t for t in (CashTender(), CardTender(), UpiTender(), WalletTender())}


# ====================================================================== the use cases
class PosPayments(PosService):
    """Counter payments of one outlet's bills (see module docstring)."""

    # ------------------------------------------------------------------ reads
    async def _payments(self, bill_id: uuid.UUID) -> list[PosPayment]:
        """PERF: uq_pos_payments_bill_key (bill_id prefix)."""
        rows = await self.uow.session.scalars(
            select(PosPayment)
            .where(PosPayment.bill_id == bill_id)
            .order_by(PosPayment.id)
            .execution_options(populate_existing=True)
        )
        return list(rows.all())

    async def _order(self, bill: PosBill, *, lock: bool) -> Order:
        if bill.order_id is None:
            raise BillNotPayableError("Send the bill to the kitchen first.")
        stmt = select(Order).where(Order.id == bill.order_id).execution_options(populate_existing=True)
        order = await self.uow.session.scalar(stmt.with_for_update() if lock else stmt)  # LOCK: the order (2nd)
        assert order is not None  # noqa: S101 - FK
        return order

    async def view(self, outlet_id: uuid.UUID, bill_id: uuid.UUID) -> PaymentView:
        bill = await self.bill(outlet_id, bill_id)
        order = await self._order(bill, lock=False)
        payments = await self._payments(bill.id)
        return PaymentView(
            bill, order, payments, totals_of(order, payments), await invoice_of(self.uow.session, order.id)
        )

    # ------------------------------------------------------------------ wallet: the customer's code
    @audit_log("pos.payment.wallet_code", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def wallet_code(
        self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, phone: str, amount_paise: int
    ) -> OtpDispatch:
        """
        Send the customer a code approving `amount_paise` from their wallet on this bill. The answer is the same
        whether or not the phone has an account (throttled per phone before the lookup, like OTP login).
        """
        bill = await self.bill(outlet_id, bill_id)
        if bill.status != BillStatus.SENT:
            raise BillNotPayableError()
        view = await self.view(outlet_id, bill_id)
        if not 0 < amount_paise <= view.totals.due_paise:
            raise OverpaymentError(f"The bill still owes {view.totals.due_paise} paise.")
        otp = OtpService(self.uow, self.container)
        await otp.throttle(OtpPurpose.POS_WALLET, Channel.SMS, phone)
        customer_id = await self.uow.session.scalar(  # PERF: uq_customers_phone (partial: live accounts)
            select(Customer.id).where(Customer.phone == phone, Customer.deleted_at.is_(None))
        )
        if customer_id is not None:
            outlet_name = await self.uow.session.scalar(select(Outlet.name).where(Outlet.id == outlet_id))
            return await otp.issue(
                OtpPurpose.POS_WALLET,
                Channel.SMS,
                phone,
                customer_id,
                binding=wallet_binding(bill.id, amount_paise),
                event=NotificationEvent.POS_WALLET_OTP,
                context={"amount": rupees(amount_paise), "outlet_name": str(outlet_name)},
            )
        log.info("pos.wallet_code.unknown_phone", phone=mask_identifier(phone))
        return otp.dispatch_info(phone)

    async def _verified_customer(self, bill_id: uuid.UUID, request: TenderRequest) -> uuid.UUID:
        if not (request.phone and request.code and request.amount_paise):
            raise InvalidInputError("A wallet payment needs the phone, the amount and the customer's code.")
        otp = OtpService(self.uow, self.container)
        row = await otp.verify(  # a wrong code is counted (and committed) before the error: nothing else ran yet
            OtpPurpose.POS_WALLET,
            Channel.SMS,
            request.phone,
            request.code,
            binding=wallet_binding(bill_id, request.amount_paise),
        )
        customer_id = await self.uow.session.scalar(
            select(Customer.id).where(
                Customer.id == row.subject_id, Customer.phone == request.phone, Customer.deleted_at.is_(None)
            )
        )
        if customer_id is None:
            raise OtpInvalidError()  # the account went away since the code was sent
        return customer_id

    # ------------------------------------------------------------------ take a payment
    @audit_log("pos.payment.take", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def pay(self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, request: TenderRequest) -> PaymentView:
        replay = await self._replay(bill_id, request)
        if replay is not None:
            return await self.view(outlet_id, bill_id)
        customer_id = await self._verified_customer(bill_id, request) if request.method is Tender.WALLET else None
        bill = await self._locked(outlet_id, bill_id, None)  # LOCK 1: the bill
        if await self._replay(bill_id, request) is not None:  # a concurrent double tap won while we waited
            return await self.view(outlet_id, bill_id)
        if bill.status != BillStatus.SENT:
            raise BillNotPayableError(f"This bill is {bill.status}.")
        shift = await self._require_shift(outlet_id, share=True)  # FOR SHARE: a concurrent close waits for us
        order = await self._order(bill, lock=True)  # LOCK 2: the order
        payments = await self._payments(bill.id)
        totals = totals_of(order, payments)
        amount = request.amount_paise if request.amount_paise is not None else totals.due_paise
        if totals.due_paise <= 0:
            raise PaymentPendingError() if totals.pending_paise else BillNotPayableError("Nothing is due.")
        if not 0 < amount <= totals.due_paise:
            raise OverpaymentError(f"The bill still owes {totals.due_paise} paise.")
        payment = PosPayment(
            id=uuid7(),
            bill_id=bill.id,
            order_id=order.id,
            outlet_id=bill.outlet_id,
            shift_id=shift.id,
            client_key=request.client_key,
            method=request.method,
            status=PosPaymentStatus.PENDING,
            amount_paise=amount,
            actor_id=self.actor.subject_id,
        )
        await TENDERS[request.method].take(TenderContext(self, bill, order, totals, customer_id), payment, request)
        if payment.status == PosPaymentStatus.CAPTURED:
            payment.captured_at = func.now()
        self.uow.session.add(payment)
        try:
            async with self.uow.session.begin_nested():  # a savepoint: a UNIQUE refusal keeps the transaction
                await self.uow.session.flush()
        except IntegrityError:
            raise PaymentPendingError() from None  # uq_pos_payments_pending (the key was re-checked under the lock)
        await self._settle(bill, order)
        log.info(
            "pos.payment.taken",
            bill_id=str(bill.id),
            payment_id=str(payment.id),
            method=payment.method,
            status=payment.status,
            amount_paise=amount,
        )
        return await self.view(outlet_id, bill_id)

    async def _replay(self, bill_id: uuid.UUID, request: TenderRequest) -> PosPayment | None:
        row: PosPayment | None = await self.uow.session.scalar(  # PERF: uq_pos_payments_bill_key
            select(PosPayment).where(PosPayment.bill_id == bill_id, PosPayment.client_key == request.client_key)
        )
        if row is None:
            return None
        if row.method != request.method or (
            request.amount_paise is not None and row.amount_paise != request.amount_paise
        ):
            raise IdempotencyKeyReusedError("This key was used for a different payment on this bill.")
        return row

    # ------------------------------------------------------------------ UPI: check / cancel
    @audit_log("pos.payment.check", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def check(self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, payment_id: uuid.UUID) -> PaymentView:
        """Ask the gateway about a PENDING UPI payment: CAPTURED counts (maybe settling the bill); FAILED frees it."""
        bill, order, payment = await self._pending(outlet_id, bill_id, payment_id)
        if payment is not None:
            try:
                handle = await payment_gateway(self.container).status(str(payment.reference))
            except PaymentGatewayUnavailableError as exc:
                raise GatewayDownError() from exc
            self._apply_gateway(payment, handle.status)
            await self.uow.session.flush()
            await self._settle(bill, order)
        return await self.view(outlet_id, bill_id)

    @audit_log("pos.payment.cancel", entity="pos_bill", entity_arg="bill_id", snapshot="_snap_bill")
    async def cancel(self, *, outlet_id: uuid.UUID, bill_id: uuid.UUID, payment_id: uuid.UUID) -> PaymentView:
        """Withdraw a PENDING QR. If the customer paid meanwhile the gateway says so: the payment counts instead."""
        bill, order, payment = await self._pending(outlet_id, bill_id, payment_id)
        if payment is not None:
            try:
                handle = await payment_gateway(self.container).void(str(payment.reference))
            except PaymentGatewayUnavailableError as exc:
                raise GatewayDownError() from exc
            if handle.status is GatewayStatus.CAPTURED:
                self._apply_gateway(payment, GatewayStatus.CAPTURED)
            else:
                payment.status = PosPaymentStatus.CANCELLED
            await self.uow.session.flush()
            await self._settle(bill, order)
        return await self.view(outlet_id, bill_id)

    async def _pending(
        self, outlet_id: uuid.UUID, bill_id: uuid.UUID, payment_id: uuid.UUID
    ) -> tuple[PosBill, Order, PosPayment | None]:
        """Lock bill -> order; the payment if it is still PENDING (else None: already decided, nothing to do)."""
        bill = await self._locked(outlet_id, bill_id, None)
        order = await self._order(bill, lock=True)
        payment = await self.uow.session.get(PosPayment, payment_id, populate_existing=True)
        if payment is None or payment.bill_id != bill.id:
            raise NotFoundError("Payment not found")
        return bill, order, payment if payment.status == PosPaymentStatus.PENDING else None

    @staticmethod
    def _apply_gateway(payment: PosPayment, status: GatewayStatus) -> None:
        if status is GatewayStatus.CAPTURED:
            payment.status = PosPaymentStatus.CAPTURED
            payment.captured_at = func.now()
        elif status in (GatewayStatus.FAILED, GatewayStatus.VOIDED):
            payment.status = PosPaymentStatus.FAILED

    # ------------------------------------------------------------------ settle
    async def _settle(self, bill: PosBill, order: Order) -> None:
        """Captured == grand total -> PAID bill, CAPTURED order, the invoice (in this transaction)."""
        payments = await self._payments(bill.id)
        totals = totals_of(order, payments)
        if not totals.settled or bill.status == BillStatus.PAID:
            return
        move(bill, BillStatus.PAID)
        apply_capture(order, 0)  # 9c-1: the ONE capture path (payments.capture); a paid counter bill is never refunded
        order.payment_method = order_method(payments)
        await self.uow.session.flush()
        captured = [p for p in payments if p.status == PosPaymentStatus.CAPTURED]
        await issue_counter_sale(self.uow.session, order, [(p.method, p.amount_paise) for p in captured])
        await self.uow.session.refresh(bill)


def payment_rows(view: PaymentView) -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "method": p.method,
            "status": p.status,
            "amount_paise": p.amount_paise,
            "tendered_paise": p.tendered_paise,
            "change_paise": p.change_paise,
            "reference": p.reference,
            "pay_url": p.pay_url if p.status == PosPaymentStatus.PENDING else None,
            "shift_id": p.shift_id,
            "created_at": p.created_at,
        }
        for p in view.payments
    ]
