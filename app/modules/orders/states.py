"""
PURPOSE:    The order lifecycle (State pattern, SPEC 1A item 14): one class per OrderStatus declaring its allowed
            transitions (from static_data.order_status.ORDER_TRANSITIONS, the one table), whether the customer may
            modify / cancel in it, and its entry side effects. OrderStateMachine is the ONLY writer of `orders.status`
            after placement: customer cancel (5c), outlet confirm / reject and the kitchen flow (Phase 7), delivery
            (Phase 9), refunds (Phase 6) all go through `transition()`.
LAYER:      modules / orders (domain + persistence)
DEPENDS ON: SQLAlchemy, orders.models, orders.errors, static_data.order_status
USED BY:    orders.changes (modify / cancel), orders.closing / orders.outlet (7a), kitchen.tickets (7a), refunds

CONCURRENCY:
  - `lock()` takes the order row FOR UPDATE (bounded by ORDER_LOCK_TIMEOUT_MS -> 503 ORDER_BUSY) and reads the DB
    clock in the SAME statement: every window check uses that `now`, never an app server's clock.
  - `transition()` is a compare-and-set: UPDATE ... WHERE id AND status = <from> AND version = <seen>. Under the row
    lock it always matches; without it (a caller that forgot to lock) a concurrent change makes it match nothing ->
    StaleOrderError, never a lost update. The status-log row is written in the same transaction.
RULE: a status change is never a self-transition, and a modify is NOT a status change (no history row: the revision
      and the OrderModified event are its record, ADR 0025).
"""

from __future__ import annotations

import uuid
from abc import ABC
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.common.static_data.order_status import ORDER_TRANSITIONS, OrderStatus
from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.orders.errors import InvalidOrderTransitionError, OrderBusyError, StaleOrderError
from app.modules.orders.models import Order, OrderStatusLog

log = get_logger()
LOCK_NOT_AVAILABLE = "55P03"


class OrderState(ABC):
    """
    PATTERN:      State.
    WHY:          What a customer, the outlet or a job may do with an order depends only on its status. One class per
                  status keeps each rule in one place (`can_customer_modify` is True ONLY in PendingState, SPEC), and
                  the allowed edges come from ONE table (ORDER_TRANSITIONS) that the machine enforces on every change.
    HOW TO EXTEND: entry columns go in `on_enter_values` (CANCELLED, REJECTED); side effects that need other
                  modules (KOTs on CONFIRMED, 7a) are events written by the caller in the same transaction, never
                  calls from here. A new status = a member in static_data + its edges + a class registered in STATES
                  (a unit test checks every status has exactly one class).
    USED BY:      OrderStateMachine, orders.changes (modify / cancel guards), orders.outlet (7a staff flow),
                  kitchen.tickets (7a auto-advance), orders.schemas (modifiable_until)
    """

    status: ClassVar[OrderStatus]
    can_customer_modify: ClassVar[bool] = False
    can_customer_cancel: ClassVar[bool] = False

    @property
    def allowed_transitions(self) -> frozenset[OrderStatus]:
        return ORDER_TRANSITIONS[self.status]

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        """Extra columns written by the SAME compare-and-set UPDATE that enters this state."""
        return {}


class PendingState(OrderState):
    status = OrderStatus.PENDING
    can_customer_modify = True  # RULE: modify ONLY while PENDING (and inside the window)
    can_customer_cancel = True  # RULE: cancel whenever PENDING (no window)


class ConfirmedState(OrderState):
    status = OrderStatus.CONFIRMED


class PreparingState(OrderState):
    status = OrderStatus.PREPARING


class ReadyState(OrderState):
    status = OrderStatus.READY


class OutForDeliveryState(OrderState):
    status = OrderStatus.OUT_FOR_DELIVERY


class DeliveredState(OrderState):
    status = OrderStatus.DELIVERED


class CancelledState(OrderState):
    status = OrderStatus.CANCELLED

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        return {"cancelled_at": func.now(), "cancel_reason": reason}


class RejectedState(OrderState):
    status = OrderStatus.REJECTED

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        return {"rejected_at": func.now(), "reject_reason": reason}  # 7a: CHECK reject_data pairs them


class RefundedState(OrderState):
    status = OrderStatus.REFUNDED


class FailedDeliveryState(OrderState):
    status = OrderStatus.FAILED_DELIVERY


STATES: dict[OrderStatus, OrderState] = {
    s.status: s
    for s in (
        PendingState(),
        ConfirmedState(),
        PreparingState(),
        ReadyState(),
        OutForDeliveryState(),
        DeliveredState(),
        CancelledState(),
        RejectedState(),
        RefundedState(),
        FailedDeliveryState(),
    )
}


def state_of(order: Order) -> OrderState:
    return STATES[OrderStatus(order.status)]


@dataclass(frozen=True, slots=True)
class LockedOrder:
    """An order row held FOR UPDATE by the current transaction, with the DB clock read in the same statement."""

    order: Order
    db_now: datetime


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    state = getattr(orig, "sqlstate", None) or getattr(getattr(orig, "__cause__", None), "sqlstate", None)
    return str(state) if state else None


class OrderStateMachine:
    """Locks orders and moves them along ORDER_TRANSITIONS (see module docstring). The caller owns COMMIT."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    async def lock(self, order_id: uuid.UUID, *, customer_id: uuid.UUID | None = None) -> LockedOrder | None:
        """
        SELECT order, now() ... FOR UPDATE (PK). `customer_id` given: someone else's order is None (IDOR -> 404).
        PERF: orders PK. Lock wait past ORDER_LOCK_TIMEOUT_MS -> OrderBusyError (503, retryable).
        """
        # Value is an int from validated settings, never user input.
        await self.session.execute(text(f"SET LOCAL lock_timeout = '{int(self.settings.ORDER_LOCK_TIMEOUT_MS)}ms'"))
        stmt = select(Order, func.now()).where(Order.id == order_id)
        if customer_id is not None:
            stmt = stmt.where(Order.customer_id == customer_id)
        stmt = stmt.with_for_update(of=Order).execution_options(populate_existing=True)
        try:
            row = (await self.session.execute(stmt)).first()
        except DBAPIError as exc:
            if _sqlstate(exc) == LOCK_NOT_AVAILABLE:
                log.warning("order.lock_timeout", order_id=str(order_id))
                raise OrderBusyError() from exc
            raise
        return None if row is None else LockedOrder(row[0], row[1])

    async def transition(
        self,
        order: Order,
        target: OrderStatus,
        *,
        actor_type: str,
        actor_id: uuid.UUID | None,
        reason: str | None,
        also_set: dict[str, Any] | None = None,
    ) -> OrderStatusLog:
        """
        Move `order` to `target` with a compare-and-set on (status, version), write the status-log row, and apply
        the target state's entry values plus `also_set` IN THE SAME UPDATE (one version bump per change).
        Raises InvalidOrderTransitionError (edge not in the table) or StaleOrderError (CAS matched nothing).
        """
        current = state_of(order)
        if target not in current.allowed_transitions:
            raise InvalidOrderTransitionError(f"An order cannot move from {current.status} to {target}.")
        await self.session.flush()  # pending ORM changes first: the CAS below must see the version they produced
        seen = order.version
        values: dict[str, Any] = {
            "status": target.value,
            "version": Order.version + 1,
            "updated_at": func.now(),
            **STATES[target].on_enter_values(reason),
            **(also_set or {}),
        }
        result = await self.session.execute(
            update(Order)
            .where(Order.id == order.id, Order.status == current.status.value, Order.version == seen)
            .values(**values)
            .returning(Order.version)
            .execution_options(synchronize_session=False)
        )
        new_version = result.scalar_one_or_none()
        if new_version is None:
            raise StaleOrderError("The order changed meanwhile. Reload it and retry.")
        # mirror on the instance WITHOUT marking it dirty (no second ORM UPDATE / version bump at flush)
        await self.session.refresh(order)
        set_committed_value(order, "version", new_version)
        entry = OrderStatusLog(
            order_id=order.id,
            from_status=current.status.value,
            to_status=target.value,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
        )
        self.session.add(entry)
        await self.session.flush()
        log.info("order.transition", order_id=str(order.id), from_status=current.status.value, to_status=target.value)
        return entry
