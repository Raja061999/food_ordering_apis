"""
PURPOSE:    Close an order that will not be fulfilled (5c customer cancel, 7a staff reject / staff cancel / the
            auto-reject job): ONE implementation of "stock back, every captured paisa due back, status through the
            state machine, event, coupon released" so the four callers cannot drift apart.
LAYER:      modules / orders (application)
DEPENDS ON: orders (states, events, money, repository), checkout.stock, coupons.redemption
USED BY:    orders.changes (customer cancel), orders.outlet (reject, staff cancel, auto-reject)

LOCK ORDER (callers already hold the order row): [kitchen tickets, 7a staff cancel] -> stock rows (Phase 8) ->
coupon row LAST (CONCURRENCY.md). The refund itself is NOT issued here: refund_due_paise is set (derived, never
accumulated) and the payments.refunds job pays it back (6a), to the gateway / wallet it came from.
"""

from __future__ import annotations

import uuid

from app.common.static_data.coupons import ReleaseReason
from app.common.static_data.order_status import OrderStatus
from app.core.config import Settings
from app.core.uow import UnitOfWork
from app.modules.checkout.stock import StockLine, StockPort, StockUnavailableError
from app.modules.coupons.redemption import CouponRedemptionService
from app.modules.orders.errors import OrderOutOfStockError
from app.modules.orders.events import order_cancelled, order_rejected
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.money import refund_due_after_cancel
from app.modules.orders.repository import OrderRepository
from app.modules.orders.states import OrderStateMachine

CLOSING_TARGETS = (OrderStatus.CANCELLED, OrderStatus.REJECTED)


async def close_unfulfilled(
    uow: UnitOfWork,
    settings: Settings,
    machine: OrderStateMachine,
    order: Order,
    target: OrderStatus,
    *,
    stock: StockPort,
    actor_type: str,
    actor_id: uuid.UUID | None,
    reason: str,
    refund_to_wallet: bool = False,
) -> list[OrderItem]:
    """
    `order` is held FOR UPDATE by the caller (OrderStateMachine.lock) and `target` is CANCELLED or REJECTED.
    Raises InvalidOrderTransitionError when the order's state has no edge to `target`. Returns the order's lines.
    """
    assert target in CLOSING_TARGETS  # noqa: S101 - a programming error, never input
    items = await uow.repo(OrderRepository).items(order.id)
    try:
        await stock.replace(uow.session, order.id, [StockLine(i.variant_id, i.qty) for i in items], [])  # a release
    except StockUnavailableError:
        raise OrderOutOfStockError() from None  # Phase 8's port failed: nothing is written (409, retryable)
    # 9a: a delivery that has not left the outlet goes too (offer withdrawn, the rider's slot back). Lock order:
    # order (held) -> delivery -> offer -> rider. Imported here: delivery imports orders.
    # A delivery exists only from PREPARING on (the dispatch consumer): earlier closes (reject, an early cancel) skip
    # the lookup, so their statement counts are unchanged.
    from app.modules.delivery.dispatch import DISPATCHABLE  # noqa: PLC0415
    from app.modules.delivery.handover import cancel_for_order  # noqa: PLC0415

    if OrderStatus(order.status) in DISPATCHABLE:
        await cancel_for_order(uow, order.id, reason)
    due = refund_due_after_cancel(order.captured_paise, order.refunds_issued_paise)
    await machine.transition(  # the ONE status path: compare-and-set + history row
        order,
        target,
        actor_type=actor_type,
        actor_id=actor_id,
        reason=reason,
        also_set={
            "refund_due_paise": due,
            "event_version": Order.version + 1,
            "refund_to_wallet": refund_to_wallet,  # 6b: only a customer may ask for the wallet
        },
    )
    uow.add_event(order_cancelled(order, reason) if target is OrderStatus.CANCELLED else order_rejected(order))
    if order.coupon_redemption_id is not None:  # LOCK: coupon row LAST
        release = ReleaseReason.ORDER_CANCELLED if target is OrderStatus.CANCELLED else ReleaseReason.ORDER_REJECTED
        await CouponRedemptionService(uow, settings).release(order.coupon_redemption_id, release)
    return items
