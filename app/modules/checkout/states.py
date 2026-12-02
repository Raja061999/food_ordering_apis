"""
PURPOSE:    The checkout saga's states (State pattern): one class per SagaState with `advance()`, the ONE step that
            leaves that state. The runner (checkout.saga) locks the saga row, calls the current state's step inside a
            transaction, and commits the step's effect together with the new state.
              PRICED          -> reserve stock                         -> STOCK_RESERVED
              STOCK_RESERVED  -> reserve the coupon use                -> COUPON_RESERVED
              COUPON_RESERVED -> 6b: wallet part? debit it (one ORDER_PAYMENT entry) -> WALLET_DEBITED
                                 otherwise as WALLET_DEBITED below (no extra step for checkouts without a wallet)
              WALLET_DEBITED  -> COD / WALLET: place the order (one transaction) -> ORDER_PLACED
                                 ONLINE: create the payment intent      -> PAYMENT_PENDING (PARKED: the payment
                                 event / the reconciliation moves it, never the runner)
              PAYMENT_CAPTURED -> place the order (paid: never aborts)  -> ORDER_PLACED
              ORDER_PLACED    -> store the idempotent 201 answer       -> COMPLETED
              COMPENSATING    -> release coupon + stock, void the intent, reverse the wallet debit, store failure
                                 -> FAILED
LAYER:      modules / checkout (domain + persistence)
DEPENDS ON: checkout (models, stock, idempotency), coupons.redemption, orders (builder, repository, events),
            cart.repository, static_data
USED BY:    checkout.saga (CheckoutSagaRunner)

RULES:
  - Every step is idempotent: the coupon and stock holds use the key `checkout:<saga id>` (a retried step gets the
    SAME hold), the order is UNIQUE per saga, and a step only runs while the row is in its state.
  - Lock order inside a step: saga row (runner) -> cart row -> coupon row (FOR UPDATE, BEFORE any insert whose FK
    points at the coupon) -> wallet row (6b: always LAST) (CONCURRENCY.md).
  - ORDER_PLACED never compensates: the order exists; recovery completes it. Undoing an order is a CANCEL
    (orders.changes -> OrderStateMachine, 5c), never a saga compensation.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from sqlalchemy import select

from app.common.static_data.cart import CartStatus
from app.common.static_data.checkout import SagaFailure, SagaState
from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode
from app.common.static_data.payment_methods import PaymentMethod, PaymentStatus
from app.common.static_data.wallet import EntryKind
from app.core.config import Settings
from app.core.metrics import PAYMENT_LATE_CAPTURES
from app.core.responses import error_body
from app.core.uow import UnitOfWork
from app.messaging.outbox import current_trace_headers
from app.modules.cart.repository import CartRepository
from app.modules.checkout.idempotency import IdempotencyStore
from app.modules.checkout.models import CheckoutSaga
from app.modules.checkout.stock import StockLine, StockPort, StockUnavailableError
from app.modules.coupons.errors import CouponExpiredError, CouponInvalidError, CouponLimitReachedError
from app.modules.coupons.redemption import CouponRedemptionService, ReserveRequest
from app.modules.orders.builder import OrderBuilder
from app.modules.orders.events import order_placed
from app.modules.orders.repository import OrderRepository
from app.modules.payments.gateway import GatewayStatus, PaymentGateway, PaymentGatewayUnavailableError
from app.modules.payments.models import PaymentIntent
from app.modules.wallet.ledger import InsufficientWalletBalanceError, Ledger

FAILURE_CODES: dict[SagaFailure, ErrorCode] = {
    SagaFailure.COUPON_LIMIT_REACHED: ErrorCode.COUPON_LIMIT_REACHED,
    SagaFailure.COUPON_INVALID: ErrorCode.COUPON_INVALID,
    SagaFailure.COUPON_EXPIRED: ErrorCode.COUPON_EXPIRED,
    SagaFailure.CART_CHANGED: ErrorCode.CART_CHANGED,
    SagaFailure.OUT_OF_STOCK: ErrorCode.OUT_OF_STOCK,
    SagaFailure.DEADLINE_EXCEEDED: ErrorCode.CHECKOUT_FAILED,
    SagaFailure.PAYMENT_FAILED: ErrorCode.PAYMENT_FAILED,
    SagaFailure.PAYMENT_TIMEOUT: ErrorCode.PAYMENT_TIMED_OUT,
    SagaFailure.PAYMENT_GATEWAY_UNAVAILABLE: ErrorCode.PAYMENT_GATEWAY_UNAVAILABLE,
    SagaFailure.INSUFFICIENT_WALLET_BALANCE: ErrorCode.INSUFFICIENT_WALLET_BALANCE,
}


class SagaAbort(Exception):  # noqa: N818 - a control-flow signal, not an error the API maps
    """A step found a business reason the checkout cannot finish: compensate with `failure`."""

    def __init__(self, failure: SagaFailure) -> None:
        super().__init__(failure.value)
        self.failure = failure


@dataclass(slots=True)
class StepContext:
    uow: UnitOfWork
    saga: CheckoutSaga  # locked FOR UPDATE by the runner
    settings: Settings
    stock: StockPort
    gateway: PaymentGateway | None = None  # ONLINE steps (intent creation, void); None in COD-only runners

    @property
    def key(self) -> str:
        return f"checkout:{self.saga.id}"


def success_body(saga: CheckoutSaga, order_id: uuid.UUID, pricing: dict[str, Any]) -> dict[str, Any]:
    """The 201 answer, stored on the idempotency key and replayed verbatim."""
    return {
        "success": True,
        "message": "Order placed",
        "data": {
            "saga_id": str(saga.id),
            "state": SagaState.COMPLETED.value,
            "order": {
                "id": str(order_id),
                "status": "PENDING",
                "payment_method": saga.payment_method,
                "payable_paise": pricing["payable_paise"] - saga.wallet_paise,
                "wallet_applied_paise": saga.wallet_paise,
            },
        },
        "meta": {},
        "errors": [],
    }


def failure_answer(failure: SagaFailure) -> tuple[int, dict[str, Any]]:
    code = FAILURE_CODES[failure]
    return ERROR_SPECS[code].http_status, error_body(code)


class SagaStateHandler(ABC):
    """
    PATTERN:      State.
    WHY:          What the saga may do next depends only on its state. One class per state keeps each step small and
                  testable on its own (failure injection per step), and the allowed edges live in ONE table
                  (static_data.checkout.SAGA_TRANSITIONS) that the runner enforces on every advance.
    HOW TO EXTEND: 5b-2 adds PAYMENT_PENDING: a handler that creates the payment intent and returns PAYMENT_PENDING;
                  the payment event (not the runner) moves it on. Add the state to the table first.
    USED BY:      checkout.saga.CheckoutSagaRunner (HANDLERS)
    """

    state: ClassVar[SagaState]

    @abstractmethod
    async def advance(self, ctx: StepContext) -> SagaState: ...


class Priced(SagaStateHandler):
    state = SagaState.PRICED

    async def advance(self, ctx: StepContext) -> SagaState:
        snap = ctx.saga.snapshot
        lines = [StockLine(uuid.UUID(str(ln["variant_id"])), int(ln["qty"])) for ln in snap["pricing"]["lines"]]
        try:
            hold = await ctx.stock.reserve(ctx.uow.session, ctx.key, uuid.UUID(snap["outlet"]["id"]), lines)
        except StockUnavailableError:
            raise SagaAbort(SagaFailure.OUT_OF_STOCK) from None
        ctx.saga.stock_hold_id = hold
        return SagaState.STOCK_RESERVED


class StockReserved(SagaStateHandler):
    state = SagaState.STOCK_RESERVED

    async def advance(self, ctx: StepContext) -> SagaState:
        coupon = ctx.saga.snapshot.get("coupon")
        if not coupon or not coupon["applicable"]:
            return SagaState.COUPON_RESERVED  # nothing to hold
        req = ReserveRequest(
            coupon_id=uuid.UUID(coupon["id"]),
            customer_id=ctx.saga.customer_id,
            order_ref=str(ctx.saga.id),
            idempotency_key=ctx.key,
            item_discount_paise=coupon["item_discount_paise"],
            delivery_discount_paise=coupon["delivery_discount_paise"],
            engine_version=coupon["engine_version"],
            rounding_strategy=coupon["rounding_strategy"],
        )
        try:
            redemption = await CouponRedemptionService(ctx.uow, ctx.settings).reserve(req)
        except CouponLimitReachedError:
            raise SagaAbort(SagaFailure.COUPON_LIMIT_REACHED) from None
        except CouponExpiredError:
            raise SagaAbort(SagaFailure.COUPON_EXPIRED) from None
        except CouponInvalidError:
            raise SagaAbort(SagaFailure.COUPON_INVALID) from None
        # CouponBusyError (lock wait timed out) propagates: transient, the step is retried (same key, same hold)
        ctx.saga.coupon_id = req.coupon_id
        ctx.saga.coupon_redemption_id = redemption.id
        return SagaState.COUPON_RESERVED


async def _place_order(ctx: StepContext, *, paid: bool) -> SagaState:
    """
    Order + lines + log, cart CHECKED_OUT, coupon redeemed, OrderPlaced: ONE transaction.
    `paid` (ONLINE, after the capture): the customer paid for the SNAPSHOT, so a cart edited meanwhile never aborts the
    placement (the cart is checked out only if it is still the one that was priced); unpaid (COD) aborts CART_CHANGED.
    """
    saga, snap = ctx.saga, ctx.saga.snapshot
    orders = ctx.uow.repo(OrderRepository)
    existing = await orders.by_saga(saga.id)  # idempotent: a retried step after a lost COMMIT answer
    if existing is not None:
        saga.order_id = existing.id
        return SagaState.ORDER_PLACED
    carts = ctx.uow.repo(CartRepository)
    locked = await carts.lock_in_id_order([saga.cart_id]) if saga.cart_id else {}  # LOCK: cart row
    cart = locked.get(saga.cart_id) if saga.cart_id else None
    unchanged = cart is not None and cart.status == CartStatus.ACTIVE and cart.version == saga.cart_version
    if not unchanged and not paid:
        raise SagaAbort(SagaFailure.CART_CHANGED)  # edited, emptied, deleted or checked out meanwhile

    coupon = snap.get("coupon")
    order, items, log = (
        OrderBuilder(order_id=_order_id(saga))
        .for_customer(saga.customer_id, snap["customer"]["name"])
        .deliver_to(snap["address"])
        .from_outlet(uuid.UUID(snap["outlet"]["id"]), snap["outlet"]["gstin"], snap["outlet"]["state"])
        .priced(snap["pricing"])
        .with_coupon(coupon, saga.coupon_redemption_id)
        .paid_by(PaymentMethod(saga.payment_method))
        .from_checkout(saga.id, saga.cart_id if unchanged else None)
        .in_zone(snap.get("zone"))
        .with_wallet(saga.wallet_paise)
        .build()
    )
    if saga.coupon_redemption_id is not None:
        # COD: placing the order is the commitment (5b-1 decision); ONLINE: the capture is (ADR 0013). A cancel
        # (orders.changes, 5c) releases it (REDEEMED -> RELEASED).
        # SAFETY: redeem BEFORE inserting the order. The order's FK to coupons takes FOR KEY SHARE on the coupon row;
        # taking that first and FOR UPDATE second lets two placements each hold KEY SHARE and wait for the other's
        # (a deadlock, found by the 50-buyer race). FOR UPDATE first: the FK check then rides on our lock.
        await CouponRedemptionService(ctx.uow, ctx.settings).redeem(saga.coupon_redemption_id)  # LOCK: coupon
    await orders.add_placed(order, items, log)
    if unchanged and cart is not None:
        cart.status = CartStatus.CHECKED_OUT  # the cart became this order (unique cart_id on orders too)
    ctx.uow.add_event(order_placed(order, items))
    saga.order_id = order.id
    return SagaState.ORDER_PLACED


class CouponReserved(SagaStateHandler):
    """6b: a wallet part -> debit it (WALLET_DEBITED). None -> straight on (see WalletDebited.advance)."""

    state = SagaState.COUPON_RESERVED

    async def advance(self, ctx: StepContext) -> SagaState:
        if ctx.saga.wallet_paise > 0 and ctx.saga.wallet_entry_id is None:
            return await _debit_wallet(ctx)
        return await _after_wallet(ctx)


class WalletDebited(SagaStateHandler):
    """COD / WALLET: place the order now. ONLINE: create the payment intent (for the rest) and PARK."""

    state = SagaState.WALLET_DEBITED

    async def advance(self, ctx: StepContext) -> SagaState:
        return await _after_wallet(ctx)


async def _after_wallet(ctx: StepContext) -> SagaState:
    if ctx.saga.payment_method in (PaymentMethod.COD, PaymentMethod.WALLET):
        # WALLET is NOT "paid" like a capture: the debit can be reversed, so a cart edited meanwhile still aborts
        return await _place_order(ctx, paid=False)
    return await _create_intent(ctx)


async def _debit_wallet(ctx: StepContext) -> SagaState:
    """One ORDER_PAYMENT entry (key `checkout:<saga>:wallet`: a retried step finds it). LOCK: the wallet row (last)."""
    saga = ctx.saga
    try:
        posted = await Ledger(ctx.uow.session, ctx.settings).post(
            EntryKind.ORDER_PAYMENT,
            saga.customer_id,
            -saga.wallet_paise,
            key=f"{ctx.key}:wallet",
            reference_type="checkout_saga",
            reference_id=saga.id,
            actor_type="CUSTOMER",
            actor_id=saga.customer_id,
        )
    except InsufficientWalletBalanceError:
        raise SagaAbort(SagaFailure.INSUFFICIENT_WALLET_BALANCE) from None  # spent elsewhere since pricing
    # WalletBusyError propagates: transient, the step is retried (same key, same entry)
    saga.wallet_entry_id = posted.entry_id
    return SagaState.WALLET_DEBITED


async def _create_intent(ctx: StepContext) -> SagaState:
    """
    One intent per saga (UNIQUE + the gateway's idempotency key `checkout:<saga>`): a retried step gets the SAME
    intent. The provider call runs inside the step (bounded by PAYMENT_GATEWAY_TIMEOUT_S, under the saga row lock).
    Provider unavailable (down, timeout, breaker open) -> compensate PAYMENT_GATEWAY_UNAVAILABLE (nothing was charged).
    """
    saga = ctx.saga
    existing = (
        await ctx.uow.session.scalars(select(PaymentIntent).where(PaymentIntent.checkout_saga_id == saga.id))
    ).one_or_none()
    if existing is None:
        if ctx.gateway is None:
            raise SagaAbort(SagaFailure.PAYMENT_GATEWAY_UNAVAILABLE)
        amount = int(saga.snapshot["pricing"]["payable_paise"]) - saga.wallet_paise  # 6b: the wallet paid the rest
        try:
            handle = await ctx.gateway.create_intent(ctx.key, amount)
        except PaymentGatewayUnavailableError:
            raise SagaAbort(SagaFailure.PAYMENT_GATEWAY_UNAVAILABLE) from None
        expires = datetime.now(UTC) + timedelta(seconds=ctx.settings.PAYMENT_TIMEOUT_S)
        ctx.uow.session.add(
            PaymentIntent(
                checkout_saga_id=saga.id,
                customer_id=saga.customer_id,
                amount_paise=amount,
                gateway=ctx.gateway.name,
                gateway_ref=handle.ref,
                status=PaymentStatus.PENDING,
                pay_url=handle.pay_url,
                expires_at=expires,
                trace_carrier=current_trace_headers(),  # the provider's notification continues THIS trace
                event_version=0,
            )
        )
        saga.deadline_at = expires  # PAYMENT_PENDING: reconciled with the gateway after this (recovery job)
    return SagaState.PAYMENT_PENDING


class PaymentCaptured(SagaStateHandler):
    """The money is taken: place the order (never compensates; a transient failure is retried until it succeeds)."""

    state = SagaState.PAYMENT_CAPTURED

    async def advance(self, ctx: StepContext) -> SagaState:
        return await _place_order(ctx, paid=True)


class OrderPlaced(SagaStateHandler):
    state = SagaState.ORDER_PLACED

    async def advance(self, ctx: StepContext) -> SagaState:
        saga = ctx.saga
        assert saga.order_id is not None  # noqa: S101 - CHECK placed_has_order
        await IdempotencyStore(ctx.uow.session).complete(
            saga.id, 201, success_body(saga, saga.order_id, saga.snapshot["pricing"])
        )
        return SagaState.COMPLETED


class Compensating(SagaStateHandler):
    state = SagaState.COMPENSATING

    async def advance(self, ctx: StepContext) -> SagaState:
        saga = ctx.saga
        if saga.coupon_redemption_id is not None:
            await CouponRedemptionService(ctx.uow, ctx.settings).release(saga.coupon_redemption_id)  # idempotent
        if saga.stock_hold_id is not None:
            await ctx.stock.release(ctx.uow.session, saga.stock_hold_id)
        await _void_intent(ctx)
        if saga.wallet_entry_id is not None:  # 6b: give the wallet part back (LOCK: the wallet row, last)
            await Ledger(ctx.uow.session, ctx.settings).post(
                EntryKind.ORDER_PAYMENT_REVERSAL,
                saga.customer_id,
                saga.wallet_paise,
                key=f"{ctx.key}:wallet:reversal",
                reference_type="checkout_saga",
                reference_id=saga.id,
                actor_type="SYSTEM",
            )
        assert saga.failure is not None  # noqa: S101 - set when compensation started
        status, body = failure_answer(SagaFailure(saga.failure))
        await IdempotencyStore(ctx.uow.session).complete(saga.id, status, body)
        return SagaState.FAILED


async def _void_intent(ctx: StepContext) -> None:
    """
    Cancel an open intent so it can never be paid later (a failed card retried on the hosted page). If the provider
    says it was CAPTURED meanwhile, the money is kept and flagged for refund (capture wins; refund = Phase 6).
    Provider unavailable -> raises (transient): the compensation is retried until the void is confirmed.
    """
    intent = (
        await ctx.uow.session.scalars(
            select(PaymentIntent).where(PaymentIntent.checkout_saga_id == ctx.saga.id).with_for_update()
        )
    ).one_or_none()
    if intent is None or intent.status not in (PaymentStatus.CREATED, PaymentStatus.PENDING, PaymentStatus.FAILED):
        return
    if ctx.gateway is None:
        raise PaymentGatewayUnavailableError("no gateway to void the intent")
    result = await ctx.gateway.void(intent.gateway_ref)
    if result.status is GatewayStatus.CAPTURED:
        intent.status = PaymentStatus.CAPTURED
        intent.needs_refund = True
        PAYMENT_LATE_CAPTURES.inc()
    else:
        intent.status = PaymentStatus.VOIDED


HANDLERS: dict[SagaState, SagaStateHandler] = {
    h.state: h
    for h in (
        Priced(),
        StockReserved(),
        CouponReserved(),
        WalletDebited(),
        PaymentCaptured(),
        OrderPlaced(),
        Compensating(),
    )
}


def _order_id(saga: CheckoutSaga) -> uuid.UUID:
    """The order id is decided at pricing and stored in the snapshot: a retried placement reuses it."""
    return uuid.UUID(saga.snapshot["order_id"])
