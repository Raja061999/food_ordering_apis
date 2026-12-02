"""
PURPOSE:    The checkout saga orchestrator (ADR 0011): runs a saga from its CURRENT state to a terminal one, one step
            per transaction, resumable at any point (the request that started it, a retry with the same
            Idempotency-Key, or the recovery job all call `run()`).
LAYER:      modules / checkout (application)
DEPENDS ON: checkout (models, states, stock), core.uow, static_data.checkout
USED BY:    checkout.facade, checkout.recovery (scheduled job), tests (failure injection)

HOW ONE STEP RUNS:
  1. new transaction; SET LOCAL lock_timeout; SELECT the saga row FOR UPDATE (the per-saga serialization point:
     two runners never execute the same step at once).
  2. terminal -> done. Past its deadline and still compensable -> start compensation (DEADLINE_EXCEEDED).
  3. the state's handler does its work; the runner checks the edge against SAGA_TRANSITIONS, writes the new state,
     and COMMITS the work and the state together. A crash before COMMIT loses both (the step is redone, with the same
     idempotency keys); a crash after COMMIT loses nothing (the next run starts from the new state).
  4. SagaAbort -> roll back the step, record the failure, move to COMPENSATING (own transaction), continue.
     Any other error -> roll back, record `last_error` + attempts (own transaction); a TRANSIENT one (lock wait on
     a hot row, deadlock victim, COUPON_BUSY) is retried in place (STEP_RETRIES, jittered), else re-raised (resume
     later).
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.checkout import (
    COMPENSABLE_SAGA_STATES,
    DEADLINE_SAGA_STATES,
    PARKED_SAGA_STATES,
    SAGA_TRANSITIONS,
    TERMINAL_SAGA_STATES,
    SagaFailure,
    SagaState,
)
from app.core.config import Settings
from app.core.db_errors import transient_reason
from app.core.logging import get_logger
from app.core.metrics import CHECKOUT_SAGA_OUTCOMES, CHECKOUT_STEP_RETRIES
from app.core.uow import UnitOfWork
from app.modules.checkout.models import CheckoutSaga
from app.modules.checkout.states import HANDLERS, SagaAbort, StepContext
from app.modules.checkout.stock import StockPort, stock_port
from app.modules.coupons.errors import CouponBusyError
from app.modules.payments.gateway import PaymentGateway, PaymentGatewayUnavailableError
from app.modules.wallet.ledger import WalletBusyError

log = get_logger()
STEP_RETRIES = 3
STEP_BACKOFF_S = 0.05


def _transient(exc: BaseException) -> bool:
    busy = (CouponBusyError, WalletBusyError, PaymentGatewayUnavailableError)
    return isinstance(exc, busy) or transient_reason(exc) is not None


class FaultInjector(Protocol):
    """Test seam: called around every step's COMMIT (failure-injection tests crash here)."""

    async def before_commit(self, state: SagaState) -> None: ...

    async def after_commit(self, state: SagaState) -> None: ...


class NoFaults:
    async def before_commit(self, state: SagaState) -> None:
        return None

    async def after_commit(self, state: SagaState) -> None:
        return None


class IllegalSagaTransitionError(RuntimeError):
    """A handler returned an edge the transition table does not allow: a code bug, never data."""


class CheckoutSagaRunner:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        stock: StockPort | None = None,
        faults: FaultInjector | None = None,
        gateway: PaymentGateway | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.stock = stock or stock_port()
        self.gateway = gateway
        self.faults: FaultInjector = faults or NoFaults()

    async def run(self, saga_id: uuid.UUID) -> SagaState:
        """
        Advance until terminal; returns the terminal state. A step that failed on a TRANSIENT database condition
        (lock wait timeout on a hot coupon row, deadlock victim, serialization failure, COUPON_BUSY) is retried here
        up to STEP_RETRIES times with jittered backoff (nothing was committed, the step is idempotent). Any other
        error, or retries exhausted, raises with the state kept (resumed by a same-key retry or the recovery job).
        """
        retries = 0
        while True:
            try:
                state = await self._step(saga_id)
            except Exception as exc:
                if retries >= STEP_RETRIES or not _transient(exc):
                    raise
                retries += 1
                reason = (
                    "coupon_busy"
                    if isinstance(exc, CouponBusyError)
                    else "wallet_busy"
                    if isinstance(exc, WalletBusyError)
                    else transient_reason(exc)
                )
                CHECKOUT_STEP_RETRIES.labels(reason=reason or "unknown").inc()
                log.info("checkout.saga_step_retry", saga_id=str(saga_id), attempt=retries, reason=reason)
                await asyncio.sleep(STEP_BACKOFF_S * retries * (0.5 + secrets.randbelow(1000) / 1000))
                continue
            if state in TERMINAL_SAGA_STATES or state in PARKED_SAGA_STATES:
                return state

    async def _lock(self, uow: UnitOfWork, saga_id: uuid.UUID) -> CheckoutSaga:
        # Value is an int from validated settings, never input.
        await uow.session.execute(text(f"SET LOCAL lock_timeout = '{int(self.settings.CHECKOUT_LOCK_TIMEOUT_MS)}ms'"))
        saga = (
            await uow.session.scalars(
                select(CheckoutSaga)
                .where(CheckoutSaga.id == saga_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
        return saga

    async def _step(self, saga_id: uuid.UUID) -> SagaState:
        async with UnitOfWork(self.session_factory) as uow:
            saga = await self._lock(uow, saga_id)  # LOCK: saga row (held until COMMIT / ROLLBACK)
            current = SagaState(saga.state)
            if current in TERMINAL_SAGA_STATES or current in PARKED_SAGA_STATES:
                return current  # parked: the payment event / the reconciliation moves it, never a runner step
            if current in DEADLINE_SAGA_STATES and saga.deadline_at <= datetime.now(UTC):
                await uow.rollback()
                await self._start_compensation(saga_id, SagaFailure.DEADLINE_EXCEEDED)
                return SagaState.COMPENSATING
            ctx = StepContext(uow=uow, saga=saga, settings=self.settings, stock=self.stock, gateway=self.gateway)
            try:
                nxt = await HANDLERS[current].advance(ctx)
            except SagaAbort as abort:
                await uow.rollback()
                await self._start_compensation(saga_id, abort.failure)
                return SagaState.COMPENSATING
            except Exception as exc:
                await uow.rollback()
                await self._record_error(saga_id, current, exc)
                raise
            if nxt not in SAGA_TRANSITIONS[current]:
                raise IllegalSagaTransitionError(f"{current} -> {nxt}")
            saga.state = nxt
            saga.attempts += 1
            saga.last_error = None
            await self.faults.before_commit(current)
            await uow.commit()
        log.info("checkout.saga_step", saga_id=str(saga_id), from_state=current.value, to_state=nxt.value)
        if nxt in TERMINAL_SAGA_STATES:
            CHECKOUT_SAGA_OUTCOMES.labels(outcome=nxt.value, failure=saga.failure or "").inc()
        await self.faults.after_commit(current)
        return nxt

    async def _start_compensation(self, saga_id: uuid.UUID, failure: SagaFailure) -> None:
        async with UnitOfWork(self.session_factory) as uow:
            saga = await self._lock(uow, saga_id)
            if SagaState(saga.state) not in COMPENSABLE_SAGA_STATES:  # someone moved it on meanwhile
                return
            saga.state = SagaState.COMPENSATING
            saga.failure = failure
            saga.attempts += 1
            await uow.commit()
        log.warning("checkout.saga_compensating", saga_id=str(saga_id), failure=failure.value)

    async def _record_error(self, saga_id: uuid.UUID, state: SagaState, exc: BaseException) -> None:
        """Bookkeeping only (type + step, never the message: it may carry data). Best effort."""
        try:
            async with UnitOfWork(self.session_factory) as uow:
                saga = await self._lock(uow, saga_id)
                saga.attempts += 1
                saga.last_error = f"{state.value}: {type(exc).__name__}"
                await uow.commit()
        except Exception as err:  # noqa: BLE001 - never mask the original error
            log.warning("checkout.saga_error_not_recorded", saga_id=str(saga_id), error=type(err).__name__)
        log.warning("checkout.saga_step_failed", saga_id=str(saga_id), state=state.value, error=type(exc).__name__)
