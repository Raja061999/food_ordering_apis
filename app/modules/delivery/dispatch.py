"""
PURPOSE:    Dispatch (9a, flagship flow b, ADR 0040): a DELIVERY order gets its delivery when the kitchen starts it
            (PREPARING; READY too, if the event came late), and the dispatch loop offers it to ONE rider at a time
            (RiderAssignmentStrategy) for DELIVERY_OFFER_TIMEOUT_S. The rider accepts (a capacity slot) or rejects;
            an offer that expires, is rejected or is withdrawn puts the delivery back in the queue, and that rider is
            not asked again for it.
LAYER:      modules / delivery (application)
DEPENDS ON: delivery (models, states, strategies, riders, events, errors), orders (state machine, models), core.uow
USED BY:    delivery.consumer (create_for_order), workers.delivery_worker (run_dispatch_pass), rider router (accept /
            reject), delivery.riders (withdraw on shift end / KYC), delivery.commands / handover (withdraw)

CONCURRENCY (LOCK ORDER: order -> delivery -> offer -> rider):
  - the queue is taken with FOR UPDATE SKIP LOCKED (one delivery per short transaction): any number of dispatch
    loops (one per delivery worker replica) never offer the same delivery twice, and never wait on a dispatcher or
    rider holding one;
  - offer expiry finds candidates WITHOUT a lock, then locks the delivery (SKIP LOCKED: someone is deciding it
    now) and re-checks the offer under it: an accept racing the expiry is decided by whoever locks first;
  - accept / reject lock the delivery, then the offer (still PENDING, not expired by the DB clock), then the rider
    (capacity) LAST; uq_delivery_offers_rider_pending stops two pending offers to one rider.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import ARRAY, Uuid, bindparam, func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.delivery import (
    DELIVERY_ASSIGNED,
    DELIVERY_CREATED,
    DELIVERY_OFFERED,
    DeliveryStatus,
    OfferOutcome,
)
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.pos import Fulfilment
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.delivery.cash import check_cash_limit
from app.modules.delivery.errors import OfferNotPendingError
from app.modules.delivery.events import delivery_event
from app.modules.delivery.models import Delivery, DeliveryOffer
from app.modules.delivery.riders import check_assignable, lock_riders, take_slot
from app.modules.delivery.states import DeliveryStateMachine
from app.modules.delivery.strategies import DispatchTarget, rider_strategy
from app.modules.orders.states import OrderStateMachine

log = get_logger()
DISPATCHABLE: frozenset[OrderStatus] = frozenset({OrderStatus.PREPARING, OrderStatus.READY})


# ---------------------------------------------------------------------------------------------- creation
async def create_for_order(uow: UnitOfWork, settings: Settings, order_id: uuid.UUID) -> Delivery | None:
    """
    The order's delivery, if it needs one NOW: a DELIVERY order in PREPARING / READY with no active delivery and no
    finished one (a reattempt is the dispatcher's call). Decided under the ORDER row lock (a duplicate / late event,
    an order cancelled meanwhile: nothing). COD: the cash to collect is the order's payable (wallet part excluded).
    """
    locked = await OrderStateMachine(uow.session, settings).lock(order_id)  # LOCK 1: the order
    if locked is None:
        return None
    order = locked.order
    if order.fulfilment != Fulfilment.DELIVERY or OrderStatus(order.status) not in DISPATCHABLE:
        return None
    existing = await uow.session.scalar(select(func.count()).select_from(Delivery).where(Delivery.order_id == order.id))
    if existing:
        return None  # active, delivered, failed or cancelled already: never a second automatic one
    delivery = Delivery(
        order_id=order.id,
        outlet_id=order.outlet_id,
        attempt=1,
        status=DeliveryStatus.UNASSIGNED,
        cod_due_paise=order.payable_paise if order.payment_method == PaymentMethod.COD else 0,
    )
    uow.session.add(delivery)
    await uow.session.flush()  # uq_deliveries_order_active backs the check above
    await uow.session.refresh(delivery)
    uow.add_event(delivery_event(delivery, DELIVERY_CREATED))
    log.info("delivery.created", delivery_id=str(delivery.id), order_id=str(order.id))
    return delivery


# ---------------------------------------------------------------------------------------------- the loop
@dataclass
class DispatchPass:
    expired: int = 0
    offered: int = 0
    waiting: int = 0  # no suitable rider this pass
    offers: list[str] = field(default_factory=list)


_NEXT_UNASSIGNED = text("""
SELECT d.id, d.outlet_id, d.cod_due_paise, ST_Y(o.location::geometry) AS lat, ST_X(o.location::geometry) AS lng
FROM deliveries d
JOIN orders ord ON ord.id = d.order_id
JOIN outlets o ON o.id = d.outlet_id
WHERE d.status = 'UNASSIGNED' AND ord.status IN ('PREPARING', 'READY', 'FAILED_DELIVERY')
  AND NOT (d.id = ANY(:skip))
ORDER BY d.created_at
LIMIT 1
FOR UPDATE OF d SKIP LOCKED
""").bindparams(bindparam("skip", type_=ARRAY(Uuid())))

_EXPIRED = text("""
SELECT f.delivery_id FROM delivery_offers f
WHERE f.outcome = 'PENDING' AND f.expires_at <= now()
ORDER BY f.expires_at
LIMIT :n
""")


async def run_dispatch_pass(factory: async_sessionmaker[AsyncSession], settings: Settings) -> DispatchPass:
    """One pass: expire overdue offers, then offer up to DELIVERY_DISPATCH_BATCH queued deliveries. Each delivery is
    its own short transaction (locks held for milliseconds)."""
    run = DispatchPass()
    async with UnitOfWork(factory) as uow:
        overdue = list((await uow.session.execute(_EXPIRED, {"n": settings.DELIVERY_DISPATCH_BATCH})).scalars())
    for delivery_id in overdue:
        async with UnitOfWork(factory) as uow:
            if await _expire(uow, delivery_id):
                await uow.commit()
                run.expired += 1
    skip: list[uuid.UUID] = []
    strategy = rider_strategy(settings)
    for _ in range(settings.DELIVERY_DISPATCH_BATCH):
        async with UnitOfWork(factory) as uow:
            row = (await uow.session.execute(_NEXT_UNASSIGNED, {"skip": skip})).first()  # LOCK: SKIP LOCKED
            if row is None:
                break
            target = DispatchTarget(row.id, row.outlet_id, float(row.lat), float(row.lng), int(row.cod_due_paise))
            skip.append(row.id)  # this pass looked at it (offered or not): the next pass tries again
            rider_id = await strategy.pick(uow.session, settings, target)
            if rider_id is None:
                run.waiting += 1
                continue  # rolls back: the delivery stays UNASSIGNED
            if await _offer(uow, settings, target.delivery_id, rider_id):
                await uow.commit()
                run.offered += 1
                run.offers.append(str(target.delivery_id))
    if run.expired or run.offered:
        log.info("delivery.dispatch_pass", expired=run.expired, offered=run.offered, waiting=run.waiting)
    return run


async def _offer(uow: UnitOfWork, settings: Settings, delivery_id: uuid.UUID, rider_id: uuid.UUID) -> bool:
    """UNASSIGNED -> OFFERED to `rider_id` (the delivery row is locked). A rider who got another offer meanwhile
    (another loop): the partial UNIQUE refuses it in a SAVEPOINT, and the delivery waits for the next pass."""
    machine = DeliveryStateMachine(uow.session)
    delivery = await uow.session.get(Delivery, delivery_id)
    assert delivery is not None  # noqa: S101 - locked by the caller
    try:
        async with uow.session.begin_nested():
            # ONE statement; RETURNING gives the push its DB-clock expiry (9b-2) without a second read
            offer_id, expires_at = (
                await uow.session.execute(
                    insert(DeliveryOffer)
                    .values(
                        delivery_id=delivery_id,
                        rider_id=rider_id,
                        expires_at=func.now() + timedelta(seconds=settings.DELIVERY_OFFER_TIMEOUT_S),  # DB clock
                    )
                    .returning(DeliveryOffer.id, DeliveryOffer.expires_at)
                )
            ).one()
    except IntegrityError:
        return False
    await machine.transition(delivery, DeliveryStatus.OFFERED)
    # 9b-2: the offer push shows the countdown without a second read (the DB clock's expiry)
    event = delivery_event(
        delivery,
        DELIVERY_OFFERED,
        offered_rider_id=str(rider_id),
        offer_id=str(offer_id),
        expires_at=expires_at.isoformat(),
    )
    uow.add_event(event)
    return True


async def _expire(uow: UnitOfWork, delivery_id: uuid.UUID) -> bool:
    """An overdue offer -> EXPIRED, its delivery back to UNASSIGNED (decided under the delivery lock)."""
    delivery = await uow.session.scalar(
        select(Delivery).where(Delivery.id == delivery_id).with_for_update(skip_locked=True)
    )
    if delivery is None:
        return False  # someone is deciding it right now (an accept, a dispatcher): their outcome stands
    offer = await _pending_offer(uow.session, delivery_id, lock=True)
    due = offer is not None and await uow.session.scalar(
        select(DeliveryOffer.expires_at <= func.now()).where(DeliveryOffer.id == offer.id)  # the DB clock
    )
    if offer is None or not due:
        return False
    offer.outcome, offer.decided_at = OfferOutcome.EXPIRED.value, func.now()
    if delivery.status == DeliveryStatus.OFFERED:
        await DeliveryStateMachine(uow.session).transition(delivery, DeliveryStatus.UNASSIGNED)
    await uow.session.flush()
    return True


async def _pending_offer(session: AsyncSession, delivery_id: uuid.UUID, *, lock: bool) -> DeliveryOffer | None:
    stmt = select(DeliveryOffer).where(
        DeliveryOffer.delivery_id == delivery_id, DeliveryOffer.outcome == OfferOutcome.PENDING
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    offer: DeliveryOffer | None = await session.scalar(stmt)
    return offer


# ---------------------------------------------------------------------------------------------- the rider decides
async def _locked_offer(uow: UnitOfWork, offer_id: uuid.UUID, rider_id: uuid.UUID) -> tuple[Delivery, DeliveryOffer]:
    found = await uow.session.scalar(
        select(DeliveryOffer.delivery_id).where(DeliveryOffer.id == offer_id, DeliveryOffer.rider_id == rider_id)
    )
    if found is None:
        raise OfferNotPendingError("This offer is not yours or does not exist.")
    delivery = await DeliveryStateMachine(uow.session).lock(found)  # LOCK 1: the delivery
    offer = await uow.session.scalar(  # LOCK 2: the offer
        select(DeliveryOffer)
        .where(DeliveryOffer.id == offer_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert delivery is not None and offer is not None  # noqa: S101 - FK
    live = await uow.session.scalar(select(DeliveryOffer.expires_at > func.now()).where(DeliveryOffer.id == offer.id))
    if offer.outcome != OfferOutcome.PENDING or not live or delivery.status != DeliveryStatus.OFFERED:
        raise OfferNotPendingError()
    return delivery, offer


async def accept_offer(uow: UnitOfWork, settings: Settings, offer_id: uuid.UUID, rider_id: uuid.UUID) -> Delivery:
    delivery, offer = await _locked_offer(uow, offer_id, rider_id)
    rider = (await lock_riders(uow.session, [rider_id])).get(rider_id)  # LOCK 3: the rider (capacity), last
    check_assignable(rider, delivery.outlet_id)
    assert rider is not None  # noqa: S101 - check_assignable raised otherwise
    # 9c-1: the binding cash-limit check, under the rider lock (the offer's pre-filter took none). The offer stays
    # PENDING and expires (the rider is then not asked again for this delivery).
    await check_cash_limit(uow.session, settings, rider, delivery.cod_due_paise, at="accept")
    take_slot(rider)
    offer.outcome, offer.decided_at = OfferOutcome.ACCEPTED.value, func.now()
    await DeliveryStateMachine(uow.session).transition(
        delivery, DeliveryStatus.ACCEPTED, also_set={"rider_id": rider_id}
    )
    uow.add_event(delivery_event(delivery, DELIVERY_ASSIGNED, by="rider"))
    return delivery


async def reject_offer(uow: UnitOfWork, offer_id: uuid.UUID, rider_id: uuid.UUID) -> Delivery:
    delivery, offer = await _locked_offer(uow, offer_id, rider_id)
    offer.outcome, offer.decided_at = OfferOutcome.REJECTED.value, func.now()
    await DeliveryStateMachine(uow.session).transition(delivery, DeliveryStatus.UNASSIGNED)
    return delivery


async def withdraw_pending(session: AsyncSession, delivery: Delivery) -> uuid.UUID | None:
    """The delivery's pending offer (if any) -> WITHDRAWN; the caller holds the delivery lock and moves the status.
    Returns the rider it was offered to (9b-2: their offer push is told it is gone)."""
    offer = await _pending_offer(session, delivery.id, lock=True)  # LOCK: the offer (after the delivery)
    if offer is None:
        return None
    offer.outcome, offer.decided_at = OfferOutcome.WITHDRAWN.value, func.now()
    await session.flush()
    return offer.rider_id


async def withdraw_offers_of(session: AsyncSession, rider_id: uuid.UUID) -> int:
    """Every pending offer of a rider (shift end, KYC revoked): withdrawn, the deliveries back in the queue."""
    ids = list(
        (
            await session.scalars(
                select(DeliveryOffer.delivery_id).where(
                    DeliveryOffer.rider_id == rider_id, DeliveryOffer.outcome == OfferOutcome.PENDING
                )
            )
        ).all()
    )
    machine = DeliveryStateMachine(session)
    for delivery_id in ids:
        delivery = await machine.lock(delivery_id)  # LOCK: delivery -> offer
        if delivery is None:
            continue
        await withdraw_pending(session, delivery)
        if delivery.status == DeliveryStatus.OFFERED:
            await machine.transition(delivery, DeliveryStatus.UNASSIGNED)
    return len(ids)
