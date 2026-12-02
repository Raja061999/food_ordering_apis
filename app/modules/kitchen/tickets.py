"""
PURPOSE:    KOT operations shared by the consumer, the staff order flow and the kitchen service (7a, ADR 0029):
              - create_for_order: an accepted order -> one KOT per station (routing), numbered gap-free, optionally
                auto-assigned (Strategy); idempotent per (order, station).
              - void_open_for_order: a cancelled order's open tickets -> VOID.
              - advance_order: the order follows its tickets (first started -> PREPARING, all cooked -> READY).
LAYER:      modules / kitchen (application)
DEPENDS ON: kitchen (states, numbering, routing, assignment, events, models), orders (states, events, repository)
USED BY:    kitchen.consumer (create), orders.outlet (void on staff cancel), kitchen.service (start / done / void)

LOCK ORDER: order row FIRST, then kot rows (CONCURRENCY.md). Creation: order -> advisory KOT_NUMBER lock -> INSERT.
            The chef claim takes only a kot row (SKIP LOCKED) and never waits for an order: no cycle.
RULE: tickets are created only for an order that is still CONFIRMED / PREPARING when the consumer runs: an order
      cancelled before its OrderConfirmed was consumed gets no ticket at all (nothing to void).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy import func, select

from app.common.static_data.kitchen import OPEN_KOT_STATUSES, KotEvent, KotStatus
from app.common.static_data.order_status import OrderStatus
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.kitchen.assignment import assignment_strategy
from app.modules.kitchen.events import kot_event
from app.modules.kitchen.models import Kot, KotItem
from app.modules.kitchen.numbering import business_date, next_kot_no
from app.modules.kitchen.routing import route_lines
from app.modules.kitchen.states import KotStateMachine
from app.modules.orders.events import order_status_changed
from app.modules.orders.models import Order
from app.modules.orders.repository import OrderRepository
from app.modules.orders.states import OrderStateMachine

log = get_logger()
KITCHEN_ACTIVE = (OrderStatus.CONFIRMED, OrderStatus.PREPARING)


async def create_for_order(uow: UnitOfWork, settings: Settings, order_id: uuid.UUID) -> list[Kot]:
    """The KOTs of an accepted order (missing stations only). Returns the tickets created now ([] = nothing to do)."""
    session = uow.session
    locked = await OrderStateMachine(session, settings).lock(order_id)  # LOCK 1: the order (a cancel waits)
    if locked is None or locked.order.status not in KITCHEN_ACTIVE:
        log.info("kot.create_skipped", order_id=str(order_id), status=locked.order.status if locked else None)
        return []
    order = locked.order
    existing = set((await session.scalars(select(Kot.station_code).where(Kot.order_id == order_id))).all())
    routed = await route_lines(session, order.outlet_id, await uow.repo(OrderRepository).items(order_id))
    todo = {code: lines for code, lines in routed.items() if code not in existing}
    if not todo:
        return []
    day = await business_date(session, order.outlet_id)
    strategy = assignment_strategy(settings) if settings.KITCHEN_AUTO_ASSIGN else None
    created: list[Kot] = []
    for code, lines in todo.items():
        number = await next_kot_no(session, order.outlet_id, day)  # LOCK 2: advisory (outlet, day)
        chef_id = await strategy.pick(session, order.outlet_id, code) if strategy else None
        kot = Kot(
            outlet_id=order.outlet_id,
            order_id=order_id,
            station_code=code,
            business_date=day,
            kot_no=number,
            chef_id=chef_id,
            assigned_at=func.now() if chef_id else None,
        )
        session.add(kot)
        await session.flush()
        items = [
            KotItem(kot_id=kot.id, line_no=i.line_no, variant_id=i.variant_id, name=i.name, label=i.label, qty=i.qty)
            for i in lines
        ]
        session.add_all(items)
        await session.flush()
        await session.refresh(kot)
        uow.add_event(kot_event(kot, KotEvent.CREATED, items))
        created.append(kot)
        log.info("kot.created", kot_id=str(kot.id), order_id=str(order_id), station=code, kot_no=number)
    return created


async def void_open_for_order(uow: UnitOfWork, order_id: uuid.UUID, reason: str) -> int:
    """Void every open ticket of an order whose row the caller holds FOR UPDATE. Returns how many."""
    machine = KotStateMachine(uow.session)
    open_kots = (
        await uow.session.scalars(
            select(Kot)
            .where(Kot.order_id == order_id, Kot.status.in_(sorted(OPEN_KOT_STATUSES)))
            .order_by(Kot.id)  # a stable lock order between two voiders of the same order
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    for kot in open_kots:
        await machine.transition(kot, KotStatus.VOID, reason=reason)
        uow.add_event(kot_event(kot, KotEvent.VOIDED))
    return len(open_kots)


async def advance_order(
    uow: UnitOfWork, settings: Settings, order: Order, *, actor_type: str, actor_id: uuid.UUID | None
) -> None:
    """
    The order follows its tickets (the caller holds the order row FOR UPDATE, then the ticket it changed):
    a ticket started -> CONFIRMED becomes PREPARING; every non-void ticket DONE (at least one) -> READY.
    Staff may also move the order by hand (orders.outlet): a step already taken is simply skipped.
    """
    if order.status not in KITCHEN_ACTIVE:
        return
    counts = dict(
        (
            await uow.session.execute(
                select(Kot.status, func.count()).where(Kot.order_id == order.id).group_by(Kot.status)
            )
        )
        .tuples()
        .all()
    )
    targets = kitchen_targets(OrderStatus(order.status), {KotStatus(k): int(n) for k, n in counts.items()})
    await _move(uow, settings, order, targets, actor_type=actor_type, actor_id=actor_id, reason="kitchen")


def kitchen_targets(status: OrderStatus, counts: Mapping[KotStatus, int]) -> list[OrderStatus]:
    """
    PURE rule (property-tested): the steps the order takes after its tickets changed, in order.
      - CONFIRMED and a ticket started (IN_PROGRESS or DONE) -> PREPARING
      - no ticket QUEUED / IN_PROGRESS and at least one DONE -> READY (VOID tickets do not count)
    Only CONFIRMED / PREPARING orders follow the kitchen; a step staff already took by hand is skipped.
    """
    if status not in KITCHEN_ACTIVE:
        return []
    started = counts.get(KotStatus.IN_PROGRESS, 0) + counts.get(KotStatus.DONE, 0) > 0
    still_open = counts.get(KotStatus.QUEUED, 0) + counts.get(KotStatus.IN_PROGRESS, 0) > 0
    cooked = counts.get(KotStatus.DONE, 0) > 0 and not still_open
    targets: list[OrderStatus] = []
    if status == OrderStatus.CONFIRMED and started:
        targets.append(OrderStatus.PREPARING)
    if cooked:
        targets.append(OrderStatus.READY)
    return targets


async def _move(
    uow: UnitOfWork,
    settings: Settings,
    order: Order,
    targets: Sequence[OrderStatus],
    *,
    actor_type: str,
    actor_id: uuid.UUID | None,
    reason: str,
) -> None:
    machine = OrderStateMachine(uow.session, settings)
    for target in targets:
        before = order.status
        await machine.transition(
            order,
            target,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
            also_set={"event_version": Order.version + 1},
        )
        uow.add_event(order_status_changed(order, before))
