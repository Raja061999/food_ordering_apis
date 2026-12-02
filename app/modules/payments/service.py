"""
PURPOSE:    What a payment outcome DOES to a checkout saga, in one place, used by three callers:
              - record_notification: the provider told us something (5b-2: mock dev endpoint, Phase 6: webhook) ->
                an outbox event (no state change here: the consumer applies it, exactly once);
              - apply_outcome: the payments consumer (inside its dedupe transaction) moves intent + saga;
              - reconcile: the recovery job, for a PAYMENT_PENDING saga whose payment timed out, ASKS the gateway
                (captured -> the capture wins; otherwise void -> compensate PAYMENT_TIMEOUT).
LAYER:      modules / payments (application)
DEPENDS ON: payments (models, events, gateway), checkout.models, static_data, core.metrics
USED BY:    payments.consumer, payments.dev_router, checkout.recovery

RULES (ADR 0011 addendum):
  - Lock order: saga row -> intent row (the saga runner's order: saga first).
  - CAPTURE WINS: a FAILED outcome after a capture is ignored; a CAPTURE after the saga gave up (FAILED / COMPENSATING)
    is kept (CAPTURED + needs_refund, metric + alert); the refund itself is Phase 6.
  - Every function is idempotent: the same outcome twice changes nothing the second time.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.checkout import PaymentEventType, SagaFailure, SagaState
from app.common.static_data.payment_methods import PaymentStatus
from app.core.logging import get_logger
from app.core.metrics import PAYMENT_LATE_CAPTURES, PAYMENT_OUTCOMES
from app.core.uow import UnitOfWork
from app.modules.checkout.models import CheckoutSaga
from app.modules.payments.events import payment_outcome
from app.modules.payments.gateway import GatewayStatus, PaymentGateway
from app.modules.payments.models import PaymentIntent

log = get_logger()
OPEN = (PaymentStatus.CREATED, PaymentStatus.PENDING)


@dataclass(frozen=True, slots=True)
class Applied:
    saga_id: uuid.UUID
    effect: str  # captured | failed | late_capture_refund | ignored
    run_saga: bool  # the saga can move on now (after commit)


async def _lock_saga(session: AsyncSession, saga_id: uuid.UUID) -> CheckoutSaga | None:
    return (
        await session.scalars(
            select(CheckoutSaga)
            .where(CheckoutSaga.id == saga_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()


async def _lock_intent(session: AsyncSession, **where: object) -> PaymentIntent | None:
    stmt = select(PaymentIntent).with_for_update().execution_options(populate_existing=True)
    for col, value in where.items():
        stmt = stmt.where(getattr(PaymentIntent, col) == value)
    return (await session.scalars(stmt)).one_or_none()


async def record_notification(
    uow: UnitOfWork, gateway: str, gateway_ref: str, event: PaymentEventType, failure_code: str | None
) -> uuid.UUID | None:
    """The provider's notification -> one outbox event (in the caller's transaction). None = unknown intent."""
    intent = await _lock_intent(uow.session, gateway=gateway, gateway_ref=gateway_ref)
    if intent is None:
        return None
    uow.add_event(payment_outcome(intent, event, failure_code))
    return intent.id


async def apply_outcome(
    uow: UnitOfWork, saga_id: uuid.UUID, intent_id: uuid.UUID, event: PaymentEventType, failure_code: str | None
) -> Applied:
    """Move intent + saga for one outcome, in the caller's (consumer's) transaction. Idempotent; capture wins."""
    saga = await _lock_saga(uow.session, saga_id)  # LOCK 1: saga row
    intent = await _lock_intent(uow.session, id=intent_id)  # LOCK 2: intent row
    if saga is None or intent is None:
        log.warning("payment.unknown_intent", saga_id=str(saga_id), intent_id=str(intent_id))
        return Applied(saga_id, "ignored", run_saga=False)
    if event is PaymentEventType.CAPTURED:
        return _on_captured(saga, intent)
    return _on_failed(saga, intent, failure_code)


def _on_captured(saga: CheckoutSaga, intent: PaymentIntent) -> Applied:
    PAYMENT_OUTCOMES.labels(outcome="captured").inc()
    state = SagaState(saga.state)
    already = intent.status == PaymentStatus.CAPTURED
    intent.status = PaymentStatus.CAPTURED
    if state is SagaState.PAYMENT_PENDING:
        saga.state = SagaState.PAYMENT_CAPTURED
        saga.attempts += 1
        return Applied(saga.id, "captured", run_saga=True)
    if state in (SagaState.COMPENSATING, SagaState.FAILED) and not intent.needs_refund:
        intent.needs_refund = True  # paid after we gave up: honour the money, refund it (Phase 6)
        PAYMENT_LATE_CAPTURES.inc()
        log.warning("payment.late_capture_needs_refund", saga_id=str(saga.id), intent_id=str(intent.id))
        return Applied(saga.id, "late_capture_refund", run_saga=False)
    return Applied(saga.id, "ignored" if already else "captured", run_saga=state is SagaState.PAYMENT_CAPTURED)


def _on_failed(saga: CheckoutSaga, intent: PaymentIntent, failure_code: str | None) -> Applied:
    PAYMENT_OUTCOMES.labels(outcome="failed").inc()
    if intent.status == PaymentStatus.CAPTURED:
        return Applied(saga.id, "ignored", run_saga=False)  # capture wins over an older / reordered failure
    intent.status = PaymentStatus.FAILED
    intent.failure_code = failure_code
    if saga.state == SagaState.PAYMENT_PENDING:
        saga.state = SagaState.COMPENSATING
        saga.failure = SagaFailure.PAYMENT_FAILED
        saga.attempts += 1
        return Applied(saga.id, "failed", run_saga=True)
    return Applied(saga.id, "ignored", run_saga=False)


async def reconcile(
    session_factory: async_sessionmaker[AsyncSession], gateway: PaymentGateway, saga_id: uuid.UUID
) -> str:
    """
    A PAYMENT_PENDING saga whose payment expired: ask the provider BEFORE giving up (its notification may be late).
    Gateway calls run with NO transaction open; the decision is applied under the saga lock, re-checked.
    Returns the effect: captured | timed_out | not_due | skipped. Raises PaymentGatewayUnavailableError (retry later).
    """
    async with UnitOfWork(session_factory) as uow:
        intent = (
            await uow.session.scalars(select(PaymentIntent).where(PaymentIntent.checkout_saga_id == saga_id))
        ).one_or_none()
        if intent is None:
            return "skipped"
        ref, expires_at = intent.gateway_ref, intent.expires_at
    if expires_at > datetime.now(UTC):
        return "not_due"
    seen = await gateway.status(ref)
    if seen.status is not GatewayStatus.CAPTURED:
        seen = await gateway.void(ref)  # CAPTURED here = paid in the meantime: the capture wins
    async with UnitOfWork(session_factory) as uow:
        saga = await _lock_saga(uow.session, saga_id)
        intent = await _lock_intent(uow.session, checkout_saga_id=saga_id)
        if saga is None or intent is None or saga.state != SagaState.PAYMENT_PENDING:
            await uow.rollback()
            return "skipped"  # the event got there first
        if seen.status is GatewayStatus.CAPTURED:
            intent.status = PaymentStatus.CAPTURED
            saga.state = SagaState.PAYMENT_CAPTURED
            effect = "captured"
        else:
            intent.status = PaymentStatus.VOIDED
            saga.state = SagaState.COMPENSATING
            saga.failure = SagaFailure.PAYMENT_TIMEOUT
            effect = "timed_out"
        saga.attempts += 1
        await uow.commit()
    PAYMENT_OUTCOMES.labels(outcome=f"reconciled_{effect}").inc()
    log.info("payment.reconciled", saga_id=str(saga_id), effect=effect)
    return effect
