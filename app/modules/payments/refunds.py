"""
PURPOSE:    Refunds (6a, ADR 0027): money owed back becomes refund rows, the rows become provider refunds, and the
            provider's answer settles the order, the intent and the books. Three steps, each crash-safe:
              plan   orders with refund_due_paise > 0 (5c: derived after a modify / cancel) and late captures
                     (needs_refund) -> a refund row REQUESTED, keyed (order_id, order version) / the intent; the amount
                     moves from refund_due into refunds_issued_paise IN THE SAME transaction, under the row lock
              issue  claim REQUESTED (or stale PROCESSING) rows with SKIP LOCKED -> call the provider OUTSIDE any
                     transaction, idempotent on the refund key -> settle
              settle PROCESSED -> SUCCEEDED (intent refunded_paise, payment statuses, a fully refunded CANCELLED
                     order -> REFUNDED through OrderStateMachine); PENDING -> wait (webhook / poll); FAILED -> the
                     amount goes back to refund_due (re-derived), retried by a NEW refund row, at most
                     REFUND_MAX_FAILURES times per order before it is blocked and alerted
LAYER:      modules / payments (application)
DEPENDS ON: payments (models, gateway), orders (models, states, money, events), core.metrics
USED BY:    scheduler job `payments.refunds`, payments.webhooks (refund.processed / refund.failed), tests

RULES:
  - refunds_issued_paise = refunds REQUESTED, PROCESSING or SUCCEEDED (never FAILED ones), so the 5c formula
    refund_due = max(captured - payable, 0) - refunds_issued stays true at every moment: a modify while a refund is in
    flight cannot owe it twice, and the ONLINE cap (payable <= captured - refunds_issued) already counts it.
  - Lock order: order row -> intent row -> refund row -> wallet row (6b, last) (the planner and the settle step).
  - 6b destinations: the GATEWAY gets back what it can (its capture minus its non-failed refunds) FIRST, the rest
    goes to the WALLET; everything to the wallet when the customer asked (order.refund_to_wallet) or nothing was paid
    through a gateway (COD / WALLET orders). A WALLET refund settles at once with a REFUND ledger entry whose key is
    the refund's key (exactly once).
  - The provider call never runs inside a transaction: a slow provider holds no row lock and no pool connection.
  - Exactly once at the provider: the refund key is the provider's idempotency key (mock: unique key; Razorpay: the
    payment's refunds are searched for it first), so a crash between its answer and our commit re-finds the SAME
    refund.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.checkout import RefundKind, RefundStatus
from app.common.static_data.order_status import OrderStatus
from app.common.static_data.payment_methods import PaymentStatus
from app.common.static_data.wallet import EntryKind, RefundDestination
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import REFUND_OUTCOMES
from app.core.uow import UnitOfWork
from app.modules.orders.events import order_refund
from app.modules.orders.models import Order
from app.modules.orders.money import refund_due_after_cancel, refund_due_after_modify
from app.modules.orders.states import OrderStateMachine
from app.modules.payments.gateway import (
    PaymentGateway,
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
    RefundHandle,
    RefundState,
)
from app.modules.payments.models import PaymentIntent, Refund
from app.modules.wallet.ledger import Ledger

log = get_logger()
REFUND_MAX_FAILURES = 3
REFUNDABLE = (PaymentStatus.CAPTURED, PaymentStatus.PARTIALLY_REFUNDED)


@dataclass(slots=True)
class RefundRun:
    planned: int = 0
    succeeded: int = 0
    pending: int = 0
    failed: int = 0
    retry_later: int = 0
    wrong_provider: int = 0  # the intent's provider is not the one configured: waits (alert RefundsWrongProvider)
    blocked: list[str] = field(default_factory=list)


def order_key(order: Order) -> str:
    """The identity of an order refund: (order, the order version it settles). Also the provider's key."""
    return f"refund:{order.id}:v{order.version}"


def late_key(intent: PaymentIntent) -> str:
    return f"refund:late:{intent.id}"


def derived_due(order: Order) -> int:
    if order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.REFUNDED):
        return refund_due_after_cancel(order.captured_paise, order.refunds_issued_paise)
    return refund_due_after_modify(order.captured_paise, order.grand_total_paise, order.refunds_issued_paise)


async def _intent_of(session: AsyncSession, order: Order) -> PaymentIntent | None:
    return (
        await session.scalars(
            select(PaymentIntent)
            .where(PaymentIntent.checkout_saga_id == order.checkout_saga_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()


async def _failures(session: AsyncSession, **where: object) -> int:
    stmt = select(func.count()).select_from(Refund).where(Refund.status == RefundStatus.FAILED)
    for col, value in where.items():
        stmt = stmt.where(getattr(Refund, col) == value)
    return int(await session.scalar(stmt) or 0)


async def _insert(session: AsyncSession, **values: object) -> bool:
    stmt = (
        insert(Refund)
        .values(id=uuid7(), status=RefundStatus.REQUESTED.value, attempts=0, **values)
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Refund.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _gateway_refundable(session: AsyncSession, intent: PaymentIntent | None) -> int:
    """What the provider can still give back: its captured amount minus every non-failed GATEWAY refund of it."""
    if intent is None or intent.status not in REFUNDABLE:
        return 0
    taken = await session.scalar(
        select(func.coalesce(func.sum(Refund.amount_paise), 0)).where(
            Refund.payment_intent_id == intent.id,
            Refund.destination == RefundDestination.GATEWAY,
            Refund.status != RefundStatus.FAILED,
        )
    )
    return max(intent.amount_paise - int(taken or 0), 0)


# ---------------------------------------------------------------------------------------------------------- plan
async def plan(session_factory: async_sessionmaker[AsyncSession], settings: Settings, run: RefundRun) -> None:
    """Every owed amount -> a refund row (one transaction per order / intent, under its row lock)."""
    async with session_factory() as session:
        order_ids = list(
            (
                await session.scalars(  # PERF: ix_orders_refund_due (partial: only orders that owe money)
                    select(Order.id)
                    .where(Order.refund_due_paise > 0)
                    .order_by(Order.updated_at, Order.id)
                    .limit(settings.REFUND_BATCH_SIZE)
                )
            ).all()
        )
        late_ids = list(
            (
                await session.scalars(  # PERF: ix_payment_intents_needs_refund (partial)
                    select(PaymentIntent.id)
                    .where(PaymentIntent.needs_refund)
                    .order_by(PaymentIntent.created_at)
                    .limit(settings.REFUND_BATCH_SIZE)
                )
            ).all()
        )
    for order_id in order_ids:
        await _plan_order(session_factory, settings, order_id, run)
    for intent_id in late_ids:
        await _plan_late(session_factory, intent_id, run)


async def _plan_order(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, order_id: uuid.UUID, run: RefundRun
) -> None:
    async with UnitOfWork(session_factory) as uow:
        locked = await OrderStateMachine(uow.session, settings).lock(order_id)  # LOCK 1: order row
        if locked is None or locked.order.refund_due_paise <= 0:
            return
        order = locked.order
        if await _failures(uow.session, order_id=order.id) >= REFUND_MAX_FAILURES:
            run.blocked.append(str(order.id))  # alerted (RefundsBlocked); a human decides (Phase 6b: to wallet)
            REFUND_OUTCOMES.labels(kind=RefundKind.ORDER.value, outcome="blocked").inc()
            return
        intent = await _intent_of(uow.session, order)  # LOCK 2: intent row (none: COD / WALLET orders)
        amount = order.refund_due_paise
        gateway_part = 0 if order.refund_to_wallet else await _gateway_refundable(uow.session, intent)
        to_gateway = min(amount, gateway_part)  # the provider that took the money first (D2), the rest to the wallet
        parts = [
            (RefundDestination.GATEWAY, to_gateway, order_key(order)),
            (RefundDestination.WALLET, amount - to_gateway, order_key(order) + ":wallet"),
        ]
        planned_any = False
        for destination, part, key in parts:
            if part <= 0:
                continue
            planned_any |= await _insert(
                uow.session,
                kind=RefundKind.ORDER.value,
                destination=destination.value,
                order_id=order.id,
                order_version=order.version,
                payment_intent_id=intent.id if destination is RefundDestination.GATEWAY and intent else None,
                idempotency_key=key,
                amount_paise=part,
            )
        if not planned_any:
            return  # planned already for this version (a concurrent planner won)
        order.refunds_issued_paise += amount
        order.refund_due_paise = derived_due(order)  # = 0: derived, never decremented by hand
        order.event_version = order.version + 1
        await uow.session.flush()  # ORM UPDATE ... WHERE version = seen
        await uow.session.refresh(order)
        uow.add_event(order_refund(order, "RefundRequested", amount))
        await uow.commit()
    run.planned += 1
    REFUND_OUTCOMES.labels(kind=RefundKind.ORDER.value, outcome="requested").inc()


async def _plan_late(session_factory: async_sessionmaker[AsyncSession], intent_id: uuid.UUID, run: RefundRun) -> None:
    async with UnitOfWork(session_factory) as uow:
        intent = (
            await uow.session.scalars(
                select(PaymentIntent)
                .where(PaymentIntent.id == intent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if intent is None or not intent.needs_refund:
            return
        if await _failures(uow.session, payment_intent_id=intent.id) >= REFUND_MAX_FAILURES:
            run.blocked.append(str(intent.id))
            REFUND_OUTCOMES.labels(kind=RefundKind.LATE_CAPTURE.value, outcome="blocked").inc()
            return
        open_refund = await uow.session.scalar(
            select(Refund.id).where(
                Refund.payment_intent_id == intent.id,
                Refund.status.in_([RefundStatus.REQUESTED, RefundStatus.PROCESSING]),
            )
        )
        if open_refund is not None:
            return
        failures = await _failures(uow.session, payment_intent_id=intent.id)
        if not await _insert(
            uow.session,
            kind=RefundKind.LATE_CAPTURE.value,
            payment_intent_id=intent.id,
            idempotency_key=late_key(intent) + (f":{failures}" if failures else ""),
            amount_paise=intent.amount_paise - intent.refunded_paise,
        ):
            return
        await uow.commit()
    run.planned += 1
    REFUND_OUTCOMES.labels(kind=RefundKind.LATE_CAPTURE.value, outcome="requested").inc()


# ---------------------------------------------------------------------------------------------------------- issue
@dataclass(frozen=True, slots=True)
class Claimed:
    id: uuid.UUID
    key: str
    gateway_ref: str | None  # None: a WALLET refund (no provider involved)
    gateway_name: str | None  # the provider that TOOK the money: only it can give it back
    amount_paise: int
    provider_ref: str | None
    destination: RefundDestination = RefundDestination.GATEWAY


async def _claim(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> list[Claimed]:
    """REQUESTED rows, and PROCESSING rows untouched past REFUND_CLAIM_TIMEOUT_S (a crashed issuer, or a provider that
    answered PENDING): PROCESSING + claimed_at, SKIP LOCKED (two issuers never take the same row), committed."""
    stale = datetime.now(UTC) - timedelta(seconds=settings.REFUND_CLAIM_TIMEOUT_S)
    async with UnitOfWork(session_factory) as uow:
        rows = (
            await uow.session.execute(
                select(Refund, PaymentIntent.gateway_ref, PaymentIntent.gateway)  # PERF: ix_refunds_open
                .outerjoin(PaymentIntent, PaymentIntent.id == Refund.payment_intent_id)  # WALLET rows: no intent
                .where(
                    or_(
                        Refund.status == RefundStatus.REQUESTED,
                        (Refund.status == RefundStatus.PROCESSING) & (Refund.claimed_at < stale),
                    )
                )
                .order_by(Refund.created_at)
                .limit(settings.REFUND_BATCH_SIZE)
                .with_for_update(of=Refund, skip_locked=True)
            )
        ).all()
        claimed: list[Claimed] = []
        for refund, gateway_ref, gateway_name in rows:
            refund.status = RefundStatus.PROCESSING
            refund.claimed_at = func.now()
            refund.attempts += 1
            claimed.append(
                Claimed(
                    refund.id,
                    refund.idempotency_key,
                    gateway_ref,
                    gateway_name,
                    refund.amount_paise,
                    refund.provider_ref,
                    RefundDestination(refund.destination),
                )
            )
        await uow.commit()
    return claimed


async def issue(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    gateway: PaymentGateway,
    run: RefundRun,
    *,
    faults: object = None,
) -> None:
    """Claim, call the provider (no transaction open), settle. `faults(point)` is a test hook ("after_provider")."""
    for c in await _claim(session_factory, settings):
        if c.destination is RefundDestination.WALLET:
            # 6b: no provider: the REFUND ledger entry is posted in the settle transaction (instant, exactly once)
            processed = RefundHandle("", RefundState.PROCESSED, c.amount_paise)
            outcome = await settle(session_factory, settings, c.id, processed)
            setattr(run, outcome, getattr(run, outcome) + 1)
            continue
        if c.gateway_name != gateway.name:
            # RULE: a refund goes back through the provider that took the money, never "the one configured now"
            # (found by the 6a live run: mock-paid orders after switching to Razorpay). It waits, alerted.
            await _unclaim(session_factory, c.id)
            run.wrong_provider += 1
            REFUND_OUTCOMES.labels(kind="any", outcome="wrong_provider").inc()
            log.error("refund.provider_not_configured", refund_id=str(c.id), provider=c.gateway_name)
            continue
        assert c.gateway_ref is not None  # noqa: S101 - CHECK gateway_has_intent
        try:
            if c.provider_ref is not None:
                handle = await gateway.refund_status(c.gateway_ref, c.provider_ref)  # answered PENDING before: poll
            else:
                handle = await gateway.refund(c.key, c.gateway_ref, c.amount_paise)  # idempotent on the key
        except PaymentGatewayUnavailableError:
            await _unclaim(session_factory, c.id)  # retried next run (the breaker decides how hard we push)
            run.retry_later += 1
            REFUND_OUTCOMES.labels(kind="any", outcome="retry_later").inc()
            continue
        except PaymentGatewayRejectedError as exc:
            handle = RefundHandle(c.provider_ref or "", RefundState.FAILED, c.amount_paise, exc.code[:40])
        if faults is not None:
            await faults("after_provider")  # type: ignore[operator]
        outcome = await settle(session_factory, settings, c.id, handle)
        setattr(run, outcome, getattr(run, outcome) + 1)


async def _unclaim(session_factory: async_sessionmaker[AsyncSession], refund_id: uuid.UUID) -> None:
    async with UnitOfWork(session_factory) as uow:
        refund = await uow.session.get(Refund, refund_id, with_for_update=True)
        if refund is not None and refund.status == RefundStatus.PROCESSING and refund.provider_ref is None:
            refund.status = RefundStatus.REQUESTED
            refund.claimed_at = None
            await uow.commit()


# ---------------------------------------------------------------------------------------------------------- settle
async def settle(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, refund_id: uuid.UUID, handle: RefundHandle
) -> str:
    """Apply the provider's answer for one refund (own transaction). Returns succeeded | pending | failed."""
    async with UnitOfWork(session_factory) as uow:
        outcome = await settle_in(uow, settings, refund_id, handle)
        await uow.commit()
    return outcome


async def settle_in(uow: UnitOfWork, settings: Settings, refund_id: uuid.UUID, handle: RefundHandle) -> str:
    """The settle step in the caller's transaction (the webhook's). Idempotent: a settled refund is not touched."""
    session = uow.session
    order_id, intent_id = (
        await session.execute(select(Refund.order_id, Refund.payment_intent_id).where(Refund.id == refund_id))
    ).one()
    order = None
    machine = OrderStateMachine(session, settings)
    if order_id is not None:
        locked = await machine.lock(order_id)  # LOCK 1: order row (the planner's order: order -> intent -> refund)
        order = locked.order if locked is not None else None
    intent = (
        None
        if intent_id is None
        else (
            await session.scalars(
                select(PaymentIntent)
                .where(PaymentIntent.id == intent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
    )  # LOCK 2: intent row (a WALLET refund has none)
    refund = (
        await session.scalars(
            select(Refund).where(Refund.id == refund_id).with_for_update().execution_options(populate_existing=True)
        )
    ).one()  # LOCK 3: refund row
    if refund.status in (RefundStatus.SUCCEEDED, RefundStatus.FAILED):
        return "succeeded" if refund.status == RefundStatus.SUCCEEDED else "failed"
    if handle.ref:
        refund.provider_ref = handle.ref
    kind = RefundKind(refund.kind)
    if handle.state is RefundState.PENDING:
        refund.claimed_at = func.now()  # polled again after REFUND_CLAIM_TIMEOUT_S (or settled by the webhook)
        REFUND_OUTCOMES.labels(kind=kind.value, outcome="pending").inc()
        return "pending"
    refund.settled_at = func.now()
    if handle.state is RefundState.FAILED:
        refund.status = RefundStatus.FAILED
        refund.failure_code = handle.failure_code or "refund_failed"
        if order is not None:  # the amount is owed again: back into refund_due (derived), a NEW row retries it
            order.refunds_issued_paise -= refund.amount_paise
            order.refund_due_paise = derived_due(order)
            order.event_version = order.version + 1
            await session.flush()
            await session.refresh(order)
            uow.add_event(order_refund(order, "RefundFailed", refund.amount_paise))
        log.warning("refund.failed", refund_id=str(refund.id), kind=kind.value, code=refund.failure_code)
        REFUND_OUTCOMES.labels(kind=kind.value, outcome="failed").inc()
        return "failed"
    refund.status = RefundStatus.SUCCEEDED
    if refund.destination == RefundDestination.WALLET:
        assert order is not None  # noqa: S101 - wallet refunds are order refunds
        assert order.customer_id is not None  # noqa: S101 - a wallet part / choice implies a known customer
        await Ledger(session, settings).post(  # LOCK 4 (last): the wallet row; key = the refund's own key
            EntryKind.REFUND,
            order.customer_id,
            refund.amount_paise,
            key=refund.idempotency_key,
            reference_type="refund",
            reference_id=refund.id,
            actor_type="SYSTEM",
        )
    elif intent is not None:
        intent.refunded_paise += refund.amount_paise
        if kind is RefundKind.LATE_CAPTURE:
            intent.needs_refund = False
        intent_full = intent.refunded_paise >= intent.amount_paise
        intent.status = PaymentStatus.REFUNDED if intent_full else PaymentStatus.PARTIALLY_REFUNDED
    # the app's sessions do NOT autoflush: the counts below must see this refund as SUCCEEDED
    await session.flush()
    if order is not None:
        refunded = await session.scalar(
            select(func.coalesce(func.sum(Refund.amount_paise), 0)).where(
                Refund.order_id == order.id, Refund.status == RefundStatus.SUCCEEDED
            )
        )
        full = int(refunded or 0) >= order.captured_paise  # every destination counts (6b)
        await _settle_order(uow, machine, order, full, refund.amount_paise)
    log.info("refund.succeeded", refund_id=str(refund.id), kind=kind.value, amount_paise=refund.amount_paise)
    REFUND_OUTCOMES.labels(kind=kind.value, outcome="succeeded").inc()
    return "succeeded"


async def _settle_order(uow: UnitOfWork, machine: OrderStateMachine, order: Order, full: bool, amount: int) -> None:
    session = uow.session
    still_open = await session.scalar(
        select(func.count())
        .select_from(Refund)
        .where(Refund.order_id == order.id, Refund.status.in_([RefundStatus.REQUESTED, RefundStatus.PROCESSING]))
    )
    payment_status = PaymentStatus.REFUNDED if full else PaymentStatus.PARTIALLY_REFUNDED
    settled = not still_open and order.refund_due_paise == 0
    if order.status == OrderStatus.CANCELLED and full and settled:
        # D4: only a cancelled order whose money is ALL back becomes REFUNDED (the one status path)
        await machine.transition(
            order,
            OrderStatus.REFUNDED,
            actor_type="SYSTEM",
            actor_id=None,
            reason="refunded",
            also_set={"payment_status": payment_status.value, "event_version": Order.version + 1},
        )
    else:
        order.payment_status = payment_status
        order.event_version = order.version + 1
        await session.flush()
        await session.refresh(order)
    uow.add_event(order_refund(order, "RefundSucceeded", amount))


async def settle_from_provider(uow: UnitOfWork, settings: Settings, provider_ref: str, handle: RefundHandle) -> bool:
    """A refund webhook: settle the refund the provider names (False = not ours yet: the issuer settles it)."""
    refund_id = await uow.session.scalar(select(Refund.id).where(Refund.provider_ref == provider_ref))
    if refund_id is None:
        return False
    await settle_in(uow, settings, refund_id, handle)
    return True


async def run_refunds(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, gateway: PaymentGateway
) -> RefundRun:
    """The scheduled job: plan, then issue."""
    run = RefundRun()
    await plan(session_factory, settings, run)
    await issue(session_factory, settings, gateway, run)
    return run
