"""
PURPOSE:    The outlet's side of an order (7a, ADR 0029): the staff queue, accept (PENDING -> CONFIRMED, the kitchen
            reacts to OrderConfirmed), reject (-> REJECTED: stock + coupon back, every captured paisa due back),
            the hand moves (CONFIRMED -> PREPARING -> READY -> DELIVERED for a counter / own-fleet handover until
            riders exist, Phase 9; 9c-1: a COD order's cash then goes into the staff member's open POS drawer and its
            payment is captured through payments.capture), a staff cancel of an accepted order (its open KOTs
            voided), and the auto-reject job (PENDING longer than ORDER_ACCEPT_TIMEOUT_S -> REJECTED ACCEPT_TIMEOUT).
LAYER:      modules / orders (application)
DEPENDS ON: orders (states, closing, events, repository, models), kitchen.tickets (void on cancel), audit
USED BY:    orders.router_admin, the scheduler job `orders.auto_reject`, scripts/auto_reject_orders.py

CONCURRENCY: every change locks the order row FIRST (OrderStateMachine.lock, DB clock) and moves it with the
             state machine's compare-and-set: an accept racing a customer modify / cancel serialises on that row, and
             whichever commits second finds the new status (409 INVALID_STATE_TRANSITION / ORDER_NOT_MODIFIABLE).
             `expected_version` (optional) turns a stale screen into 409 STALE_VERSION instead of acting on it.
RULES: another outlet's order is "not found" (404, never 403: no id probing across outlets). Every staff write is
       audited; the auto-reject job writes as SYSTEM (status log), never through the audit decorator.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.kitchen import RejectReason
from app.common.static_data.order_status import OPEN_STATUSES, OrderStatus
from app.common.static_data.payment_methods import PaymentMethod, SalesChannel
from app.common.static_data.pos import CashMovementKind, Fulfilment
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.checkout.stock import StockPort, stock_port
from app.modules.delivery.errors import DeliveryInProgressError
from app.modules.kitchen.tickets import void_open_for_order
from app.modules.orders.closing import close_unfulfilled
from app.modules.orders.errors import InvalidOrderTransitionError, StaleOrderError
from app.modules.orders.events import order_confirmed, order_status_changed
from app.modules.orders.models import Order
from app.modules.orders.repository import OrderRepository
from app.modules.orders.states import LockedOrder, OrderStateMachine
from app.modules.payments.capture import capture_values

log = get_logger()
ADMIN, SYSTEM = "ADMIN", "SYSTEM"
# the moves staff make by hand (accept / reject / cancel have their own endpoints)
HAND_MOVES: frozenset[OrderStatus] = frozenset({OrderStatus.PREPARING, OrderStatus.READY, OrderStatus.DELIVERED})
STAFF_CANCELLABLE: frozenset[OrderStatus] = frozenset({OrderStatus.CONFIRMED, OrderStatus.PREPARING})


class OutletOrderService:
    """Staff order use cases at one outlet (see module docstring)."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, *, stock: StockPort | None = None
    ) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor
        self.stock = stock or stock_port()

    # ------------------------------------------------------------------ reads
    async def queue(self, outlet_id: uuid.UUID, statuses: Sequence[OrderStatus] | None, limit: int) -> list[Order]:
        """Open orders of an outlet, oldest first. PERF: ix_orders_outlet_open (partial: open statuses only)."""
        wanted = sorted(statuses or OPEN_STATUSES)
        stmt = (
            select(Order)
            .where(Order.outlet_id == outlet_id, Order.status.in_(wanted))
            .order_by(Order.placed_at, Order.id)
            .limit(limit)
        )
        return list((await self.uow.session.scalars(stmt)).all())

    async def detail(self, outlet_id: uuid.UUID, order_id: uuid.UUID) -> tuple[Order, list[Any], list[Any]]:
        order = await self.uow.session.scalar(select(Order).where(Order.id == order_id, Order.outlet_id == outlet_id))
        if order is None:
            raise NotFoundError("Order not found")
        repo = self.uow.repo(OrderRepository)
        return order, await repo.items(order.id), await repo.timeline(order.id)

    def accept_by(self, order: Order) -> Any:
        """PENDING: when the auto-reject job takes it (the outlet's deadline)."""
        if order.status != OrderStatus.PENDING:
            return None
        return order.pending_at + timedelta(seconds=self.settings.ORDER_ACCEPT_TIMEOUT_S)

    async def _snap(self, order_id: uuid.UUID) -> dict[str, Any] | None:
        order = await self.uow.session.get(Order, order_id, populate_existing=True)
        if order is None:
            return None
        return {"status": order.status, "version": order.version, "refund_due_paise": order.refund_due_paise}

    async def _lock(self, outlet_id: uuid.UUID, order_id: uuid.UUID, expected_version: int | None) -> LockedOrder:
        locked = await OrderStateMachine(self.uow.session, self.settings).lock(order_id)
        if locked is None or locked.order.outlet_id != outlet_id:
            raise NotFoundError("Order not found")  # another outlet's order: IDOR -> 404
        if expected_version is not None and locked.order.version != expected_version:
            raise StaleOrderError(f"The order is at version {locked.order.version}; reload it and retry.")
        return locked

    # ------------------------------------------------------------------ writes (audited)
    @audit_log("order.accept", entity="order", entity_arg="order_id", snapshot="_snap")
    async def accept(self, *, outlet_id: uuid.UUID, order_id: uuid.UUID, expected_version: int | None) -> Order:
        """PENDING -> CONFIRMED (ends the customer's modify / cancel; the kitchen consumer creates the KOTs)."""
        order = (await self._lock(outlet_id, order_id, expected_version)).order
        await OrderStateMachine(self.uow.session, self.settings).transition(
            order,
            OrderStatus.CONFIRMED,
            actor_type=ADMIN,
            actor_id=self.actor.subject_id,
            reason="accepted",
            also_set={"event_version": Order.version + 1},
        )
        self.uow.add_event(order_confirmed(order, await self.uow.repo(OrderRepository).items(order.id)))
        log.info("order.accepted", order_id=str(order.id), outlet_id=str(outlet_id))
        return order

    @audit_log("order.reject", entity="order", entity_arg="order_id", snapshot="_snap")
    async def reject(
        self, *, outlet_id: uuid.UUID, order_id: uuid.UUID, reason: RejectReason, expected_version: int | None
    ) -> Order:
        """PENDING -> REJECTED: stock + coupon released, refund due = everything captured (the 6a job pays it)."""
        locked = await self._lock(outlet_id, order_id, expected_version)
        await close_unfulfilled(
            self.uow,
            self.settings,
            OrderStateMachine(self.uow.session, self.settings),
            locked.order,
            OrderStatus.REJECTED,
            stock=self.stock,
            actor_type=ADMIN,
            actor_id=self.actor.subject_id,
            reason=reason.value,
        )
        log.info("order.rejected", order_id=str(order_id), reason=reason.value)
        return locked.order

    @audit_log("order.status", entity="order", entity_arg="order_id", snapshot="_snap")
    async def move(
        self, *, outlet_id: uuid.UUID, order_id: uuid.UUID, target: OrderStatus, expected_version: int | None
    ) -> Order:
        """A hand move along the table (PREPARING / READY / DELIVERED). Normally the kitchen moves the order."""
        if target not in HAND_MOVES:
            raise InvalidOrderTransitionError(f"Staff cannot move an order to {target} here.")
        order = (await self._lock(outlet_id, order_id, expected_version)).order
        if target == OrderStatus.DELIVERED and order.fulfilment == Fulfilment.DELIVERY:
            # 9a: a rider leg in progress is finished by the rider (the customer's code) or its dispatcher, never by
            # a hand move; without one (a counter / own-fleet handover) staff may still mark it delivered.
            from app.modules.delivery.handover import active_delivery  # noqa: PLC0415 - delivery imports orders

            if await active_delivery(self.uow.session, order.id) is not None:
                raise DeliveryInProgressError()
        capture: dict[str, Any] = {}
        if target == OrderStatus.DELIVERED and order.payment_method == PaymentMethod.COD:
            capture = await self._cod_handover(order)
        before = order.status
        await OrderStateMachine(self.uow.session, self.settings).transition(
            order,
            target,
            actor_type=ADMIN,
            actor_id=self.actor.subject_id,
            reason="staff",
            also_set={"event_version": Order.version + 1, **capture},
        )
        self.uow.add_event(order_status_changed(order, before))
        return order

    async def _cod_handover(self, order: Order) -> dict[str, Any]:
        """
        9c-1 (ADR 0043): a COD order handed over WITHOUT a rider leg (counter pickup, own fleet): the cash is the staff
        member's to put in THEIR open POS drawer (409 POS_SHIFT_REQUIRED without one), as a COD_HANDOVER movement
        linked to the order (UNIQUE: never twice), and the order's payment is captured through the ONE capture path
        (payments.capture) in the same UPDATE as its status. Lock order: order (held) -> POS shift FOR SHARE; a
        concurrent shift close (FOR UPDATE on the shift, no order lock) cannot deadlock with it.
        """
        from app.modules.pos.drawer import open_shift_of  # noqa: PLC0415 - pos imports orders
        from app.modules.pos.errors import ShiftRequiredError  # noqa: PLC0415
        from app.modules.pos.models import PosCashMovement  # noqa: PLC0415

        due = order.payable_paise - (order.captured_paise - order.wallet_applied_paise)
        values = capture_values(order, max(due, 0))
        if due > 0:
            shift = await open_shift_of(self.uow.session, order.outlet_id, self.actor.subject_id, share=True)
            if shift is None:
                raise ShiftRequiredError("Open your POS shift: the cash for this COD order goes into your drawer.")
            self.uow.session.add(
                PosCashMovement(
                    shift_id=shift.id,
                    kind=CashMovementKind.COD_HANDOVER.value,
                    amount_paise=due,
                    reason="COD handed over without a rider",
                    actor_id=self.actor.subject_id,
                    order_id=order.id,
                )
            )
            await self.uow.session.flush()
        return values

    @audit_log("order.cancel", entity="order", entity_arg="order_id", snapshot="_snap")
    async def cancel(
        self, *, outlet_id: uuid.UUID, order_id: uuid.UUID, reason: str, expected_version: int | None
    ) -> Order:
        """CONFIRMED / PREPARING -> CANCELLED: open KOTs voided (order -> kot lock order), then closed like a reject."""
        locked = await self._lock(outlet_id, order_id, expected_version)
        order = locked.order
        if order.channel == SalesChannel.POS:  # 7c: the bill owns its order (lock order bill -> order)
            raise InvalidOrderTransitionError("A counter order is cancelled by voiding its bill (POS).")
        if order.status not in STAFF_CANCELLABLE:
            hint = " Use reject for a PENDING order." if order.status == OrderStatus.PENDING else ""
            raise InvalidOrderTransitionError(f"Staff cannot cancel a {order.status} order.{hint}")
        voided = await void_open_for_order(self.uow, order.id, f"order cancelled: {reason}")
        await close_unfulfilled(
            self.uow,
            self.settings,
            OrderStateMachine(self.uow.session, self.settings),
            order,
            OrderStatus.CANCELLED,
            stock=self.stock,
            actor_type=ADMIN,
            actor_id=self.actor.subject_id,
            reason=reason,
        )
        log.info("order.staff_cancelled", order_id=str(order_id), reason=reason, kots_voided=voided)
        return order


# ---------------------------------------------------------------- the auto-reject job (D3)
@dataclass
class AutoRejectRun:
    rejected: int = 0
    skipped: int = 0  # accepted / cancelled / modified between the scan and the lock
    order_ids: list[str] = field(default_factory=list)


async def auto_reject_stale(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, *, stock: StockPort | None = None
) -> AutoRejectRun:
    """
    PENDING orders nobody accepted within ORDER_ACCEPT_TIMEOUT_S (from pending_at, DB clock) -> REJECTED
    ACCEPT_TIMEOUT, one transaction per order. The scan takes no lock; each order is re-checked under its row lock
    (an accept that won the race is left alone). 7b: orders that became PENDING before ORDER_AUTO_REJECT_NOT_BEFORE
    are never touched (a rollout leaves the backlog to staff). PERF: ix_orders_pending_since (partial: PENDING only).
    """
    port = stock or stock_port()
    timeout = timedelta(seconds=settings.ORDER_ACCEPT_TIMEOUT_S)
    not_before = settings.ORDER_AUTO_REJECT_NOT_BEFORE  # 7b (D5): older PENDING orders are left to staff
    run = AutoRejectRun()
    scan = select(Order.id).where(Order.status == OrderStatus.PENDING.value, Order.pending_at < func.now() - timeout)
    if not_before is not None:
        scan = scan.where(Order.pending_at >= not_before)
    async with session_factory() as session:
        ids = list(
            (await session.scalars(scan.order_by(Order.pending_at).limit(settings.ORDER_AUTO_REJECT_BATCH))).all()
        )
    for order_id in ids:
        async with UnitOfWork(session_factory) as uow:
            machine = OrderStateMachine(uow.session, settings)
            locked = await machine.lock(order_id)
            if (
                locked is None
                or locked.order.status != OrderStatus.PENDING
                or locked.order.pending_at + timeout > locked.db_now
                or (not_before is not None and locked.order.pending_at < not_before)
            ):
                run.skipped += 1
                continue
            await close_unfulfilled(
                uow,
                settings,
                machine,
                locked.order,
                OrderStatus.REJECTED,
                stock=port,
                actor_type=SYSTEM,
                actor_id=None,
                reason=RejectReason.ACCEPT_TIMEOUT.value,
            )
            await uow.commit()
            run.rejected += 1
            run.order_ids.append(str(order_id))
            log.info("order.auto_rejected", order_id=str(order_id))
    return run
