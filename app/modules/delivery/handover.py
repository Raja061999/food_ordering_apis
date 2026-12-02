"""
PURPOSE:    The rider leg after acceptance (9a, ADR 0040): pickup (order READY -> OUT_FOR_DELIVERY), delivery with the
            customer's code (-> DELIVERED), failure with a reason (-> FAILED_DELIVERY), a dispatcher's reattempt (a
            NEW delivery row, attempt + 1) or handover confirmation (the code locked after too many wrong tries), and
            the cancel hook the order's ONE closing path calls.
LAYER:      modules / delivery (application)
DEPENDS ON: delivery (models, states, riders, otp, events, errors, dispatch.withdraw_pending, cash), orders (state
            machine, events)
USED BY:    rider router (pickup / deliver / fail), dispatcher router (reattempt / confirm), orders.closing
            (cancel_for_order), orders.outlet (the staff DELIVERED hand move: active_delivery), customer order detail

CONCURRENCY: LOCK ORDER order -> delivery -> offer -> rider. Every order status change here goes through
OrderStateMachine.transition (the ONE writer of orders.status) under the order row lock taken FIRST.
9c-1: DELIVERED also collects the COD cash (delivery.cash.collect_cod) under the rider lock already held, and the
order's payment capture rides the order's status UPDATE: +1 statement (the ledger INSERT) for a COD order, 0 prepaid.
9c-2a: the finishing UPDATE also measures the pay facts once (pay_facts.finish_facts: straight_m; on a failure the
attempt proof) as correlated subqueries: 0 extra statements. Pricing itself is the rider-earnings consumer's.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.delivery import (
    ACTIVE_DELIVERY,
    CANCELLABLE_DELIVERY,
    DELIVERY_CANCELLED,
    DELIVERY_CREATED,
    DELIVERY_DELIVERED,
    DELIVERY_FAILED,
    DELIVERY_PICKED_UP,
    ConfirmReason,
    DeliveryStatus,
    FailReason,
)
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.rider_cash import CollectionProof
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.delivery.cash import collect_cod
from app.modules.delivery.dispatch import withdraw_pending
from app.modules.delivery.errors import (
    DeliveryOtpInvalidError,
    DeliveryOtpLockedError,
    InvalidDeliveryTransitionError,
    OrderNotReadyError,
)
from app.modules.delivery.events import delivery_event
from app.modules.delivery.models import Delivery, Rider
from app.modules.delivery.otp import code_matches
from app.modules.delivery.pay_facts import finish_facts
from app.modules.delivery.riders import free_slot, lock_riders
from app.modules.delivery.states import DeliveryStateMachine, delivery_state
from app.modules.orders.events import order_status_changed
from app.modules.orders.models import Order
from app.modules.orders.states import OrderStateMachine

log = get_logger()
RIDER = "RIDER"
PICKUP_FROM: frozenset[OrderStatus] = frozenset({OrderStatus.READY, OrderStatus.FAILED_DELIVERY})


async def active_delivery(session: AsyncSession, order_id: uuid.UUID) -> Delivery | None:
    """The order's active delivery (PERF: uq_deliveries_order_active, partial)."""
    delivery: Delivery | None = await session.scalar(
        select(Delivery).where(Delivery.order_id == order_id, Delivery.status.in_(sorted(ACTIVE_DELIVERY)))
    )
    return delivery


async def latest_delivery(session: AsyncSession, order_id: uuid.UUID) -> Delivery | None:
    """The order's newest delivery attempt, whatever its status (PERF: uq_deliveries_order_attempt)."""
    delivery: Delivery | None = await session.scalar(
        select(Delivery).where(Delivery.order_id == order_id).order_by(Delivery.attempt.desc()).limit(1)
    )
    return delivery


async def _locked_pair(
    uow: UnitOfWork, settings: Settings, delivery_id: uuid.UUID, *, outlet_id: uuid.UUID | None = None
) -> tuple[Order, Delivery]:
    """LOCK 1 the order, LOCK 2 the delivery (the lock order). 404 for an unknown / other outlet's delivery."""
    order_id = await uow.session.scalar(select(Delivery.order_id).where(Delivery.id == delivery_id))
    if order_id is None:
        raise NotFoundError("Delivery not found")
    locked = await OrderStateMachine(uow.session, settings).lock(order_id)
    delivery = await DeliveryStateMachine(uow.session).lock(delivery_id, outlet_id=outlet_id)
    if locked is None or delivery is None:
        raise NotFoundError("Delivery not found")
    return locked.order, delivery


def _own(delivery: Delivery, rider_id: uuid.UUID) -> None:
    if delivery.rider_id != rider_id:
        raise NotFoundError("Delivery not found")  # IDOR: another rider's delivery is "not found"


async def _move_order(
    uow: UnitOfWork,
    settings: Settings,
    order: Order,
    target: OrderStatus,
    actor_id: uuid.UUID,
    reason: str,
    *,
    also: dict[str, object] | None = None,
) -> None:
    before = order.status
    await OrderStateMachine(uow.session, settings).transition(
        order,
        target,
        actor_type=RIDER,
        actor_id=actor_id,
        reason=reason,
        also_set={"event_version": Order.version + 1, **(also or {})},  # 9c-1: + the COD capture, ONE UPDATE
    )
    uow.add_event(order_status_changed(order, before))


async def pickup(
    uow: UnitOfWork, settings: Settings, delivery_id: uuid.UUID, rider_id: uuid.UUID, admin_user_id: uuid.UUID
) -> Delivery:
    """ACCEPTED -> PICKED_UP; the order READY (or FAILED_DELIVERY: a reattempt) -> OUT_FOR_DELIVERY."""
    order, delivery = await _locked_pair(uow, settings, delivery_id)
    _own(delivery, rider_id)
    if delivery.status != DeliveryStatus.ACCEPTED:
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery cannot be picked up.")
    if OrderStatus(order.status) not in PICKUP_FROM:
        raise OrderNotReadyError()
    await DeliveryStateMachine(uow.session).transition(delivery, DeliveryStatus.PICKED_UP)
    await _move_order(uow, settings, order, OrderStatus.OUT_FOR_DELIVERY, admin_user_id, "picked up")
    uow.add_event(delivery_event(delivery, DELIVERY_PICKED_UP))
    return delivery


async def _finish(
    uow: UnitOfWork, settings: Settings, delivery: Delivery, target: DeliveryStatus, **also: object
) -> Rider:
    """PICKED_UP -> DELIVERED / FAILED and the rider's slot back (rider row LAST). The CALLER flushes (9c-1: the COD
    collection changes the same rider row first, so the rider is still one UPDATE). 9c-2a: + the pay facts."""
    reason = also.get("fail_reason")
    facts = finish_facts(settings, target, reason if isinstance(reason, str) else None)
    await DeliveryStateMachine(uow.session).transition(delivery, target, also_set={**also, **facts})
    assert delivery.rider_id is not None  # noqa: S101 - CHECK rider_matches_status
    rider = (await lock_riders(uow.session, [delivery.rider_id]))[delivery.rider_id]
    free_slot(rider)
    return rider


async def deliver(
    uow: UnitOfWork,
    settings: Settings,
    delivery_id: uuid.UUID,
    rider_id: uuid.UUID,
    admin_user_id: uuid.UUID,
    code: str,
) -> Delivery:
    """
    PICKED_UP -> DELIVERED with the customer's code; the order -> DELIVERED. A wrong code is COUNTED and committed
    (the caller commits on DeliveryOtpInvalidError too: see the router), then refused; past the limit -> locked.
    """
    order, delivery = await _locked_pair(uow, settings, delivery_id)
    _own(delivery, rider_id)
    if delivery.status != DeliveryStatus.PICKED_UP:
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery cannot be delivered.")
    if delivery.otp_attempts >= settings.DELIVERY_OTP_MAX_ATTEMPTS:
        raise DeliveryOtpLockedError()
    if not code_matches(settings, delivery.id, delivery.attempt, code):
        delivery.otp_attempts += 1
        await uow.session.flush()
        raise DeliveryOtpInvalidError()
    rider = await _finish(uow, settings, delivery, DeliveryStatus.DELIVERED)
    # 9c-1: the COD cash is now in the rider's hand (ledger row + balance); the order's payment -> CAPTURED in the
    # same UPDATE as its status. Prepaid: nothing (no row, no extra statement).
    capture = await collect_cod(uow.session, order, delivery, rider, actor_id=admin_user_id, proof=CollectionProof.CODE)
    await uow.session.flush()
    await _move_order(uow, settings, order, OrderStatus.DELIVERED, admin_user_id, "delivered (code)", also=capture)
    uow.add_event(delivery_event(delivery, DELIVERY_DELIVERED, cod_due_paise=delivery.cod_due_paise))
    return delivery


async def confirm_delivered(
    uow: UnitOfWork,
    settings: Settings,
    delivery_id: uuid.UUID,
    outlet_id: uuid.UUID,
    actor_id: uuid.UUID,
    note: str,
    reason: ConfirmReason = ConfirmReason.OTHER,
) -> Delivery:
    """
    A dispatcher confirms a handover the code could not prove (locked / customer cannot see it). Audited. 9c-1: a COD
    collection row records it (proof DISPATCHER, the dispatcher as actor, the reason code and the note); the cash is
    still the RIDER's (they took it at the door).
    """
    order, delivery = await _locked_pair(uow, settings, delivery_id, outlet_id=outlet_id)
    if delivery.status != DeliveryStatus.PICKED_UP:
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery cannot be confirmed delivered.")
    rider = await _finish(uow, settings, delivery, DeliveryStatus.DELIVERED, note=note)
    capture = await collect_cod(
        uow.session,
        order,
        delivery,
        rider,
        actor_id=actor_id,
        proof=CollectionProof.DISPATCHER,
        reason_code=reason.value,
        note=note,
    )
    await uow.session.flush()
    before = order.status
    await OrderStateMachine(uow.session, settings).transition(
        order,
        OrderStatus.DELIVERED,
        actor_type="ADMIN",
        actor_id=actor_id,
        reason=f"confirmed by dispatcher ({reason.value}): {note}",
        also_set={"event_version": Order.version + 1, **capture},
    )
    uow.add_event(order_status_changed(order, before))
    uow.add_event(delivery_event(delivery, DELIVERY_DELIVERED, cod_due_paise=delivery.cod_due_paise, by="dispatcher"))
    return delivery


async def fail(
    uow: UnitOfWork,
    settings: Settings,
    delivery_id: uuid.UUID,
    rider_id: uuid.UUID,
    admin_user_id: uuid.UUID,
    reason: FailReason,
    note: str | None,
) -> Delivery:
    """PICKED_UP -> FAILED (a reason is required); the order -> FAILED_DELIVERY (a dispatcher decides what next)."""
    order, delivery = await _locked_pair(uow, settings, delivery_id)
    _own(delivery, rider_id)
    if delivery.status != DeliveryStatus.PICKED_UP:
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery cannot fail.")
    await _finish(uow, settings, delivery, DeliveryStatus.FAILED, fail_reason=reason.value, note=note)
    await uow.session.flush()
    await _move_order(uow, settings, order, OrderStatus.FAILED_DELIVERY, admin_user_id, f"delivery failed: {reason}")
    uow.add_event(delivery_event(delivery, DELIVERY_FAILED, reason=reason.value))
    return delivery


async def reattempt(uow: UnitOfWork, settings: Settings, order_id: uuid.UUID, outlet_id: uuid.UUID) -> Delivery:
    """A FAILED_DELIVERY order goes out again: a NEW delivery (attempt + 1, a new code) in the queue."""
    locked = await OrderStateMachine(uow.session, settings).lock(order_id)  # LOCK 1: the order
    if locked is None or locked.order.outlet_id != outlet_id:
        raise NotFoundError("Order not found")
    order = locked.order
    if order.status != OrderStatus.FAILED_DELIVERY:
        raise InvalidDeliveryTransitionError("Only an order whose delivery failed can be sent again.")
    if await active_delivery(uow.session, order.id) is not None:
        raise InvalidDeliveryTransitionError("This order already has a delivery in progress.")
    last = await latest_delivery(uow.session, order.id)
    delivery = Delivery(
        order_id=order.id,
        outlet_id=order.outlet_id,
        attempt=(last.attempt + 1) if last else 1,
        status=DeliveryStatus.UNASSIGNED,
        cod_due_paise=last.cod_due_paise if last else 0,
    )
    uow.session.add(delivery)
    await uow.session.flush()
    await uow.session.refresh(delivery)
    uow.add_event(delivery_event(delivery, DELIVERY_CREATED, reattempt=True))
    return delivery


async def cancel_for_order(uow: UnitOfWork, order_id: uuid.UUID, reason: str) -> Delivery | None:
    """
    The order is being cancelled (orders.closing, the order row already locked by the caller): its delivery, if it
    has not left the outlet, is CANCELLED; a pending offer withdrawn; the rider's slot given back. A PICKED_UP one
    cannot be cancelled here (the order is OUT_FOR_DELIVERY then: no cancel edge).
    """
    session = uow.session
    found = await active_delivery(session, order_id)
    if found is None:
        return None
    machine = DeliveryStateMachine(session)
    delivery = await machine.lock(found.id)  # LOCK 2: the delivery
    if delivery is None or not delivery_state(delivery).is_active:
        return None
    if delivery.status not in CANCELLABLE_DELIVERY:
        raise InvalidDeliveryTransitionError("The food has left the outlet; this delivery cannot be cancelled.")
    withdrawn = await withdraw_pending(session, delivery)  # LOCK 3: the offer
    holder = delivery.rider_id if delivery.status == DeliveryStatus.ACCEPTED else None
    await machine.transition(delivery, DeliveryStatus.CANCELLED, also_set={"note": reason[:300]})
    if holder is not None:
        free_slot((await lock_riders(session, [holder]))[holder])  # LOCK 4: the rider, last
        await session.flush()
    extra = {"withdrawn_rider_id": str(withdrawn)} if withdrawn else {}
    uow.add_event(delivery_event(delivery, DELIVERY_CANCELLED, reason=reason[:120], **extra))
    log.info("delivery.cancelled", delivery_id=str(delivery.id), order_id=str(order_id))
    return delivery
