"""
PURPOSE:    The saga recovery job (`checkout.resume_sagas`): finds LIVE sagas nobody has touched for
            CHECKOUT_STEP_STUCK_S (the request that ran them crashed or timed out) and runs them on: forward if they
            can still finish, compensation once past their deadline (DEADLINE_EXCEEDED; never for ORDER_PLACED).
            5b-2: PAYMENT_PENDING sagas past their payment expiry are RECONCILED first: the provider is asked (a
            capture wins: the order is placed), otherwise the intent is voided and the saga compensates
            (PAYMENT_TIMEOUT).
LAYER:      modules / checkout (scheduled job body)
DEPENDS ON: checkout.saga, checkout.models
USED BY:    scheduler.registry ("checkout.resume_sagas", every minute; one runner at a time: the job lock)

SAFETY: running a saga that a live request is also running is harmless: every step locks the saga row and re-reads
        its state, so the second runner either waits and finds the step done, or times out and tries next minute.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.checkout import PARKED_SAGA_STATES, TERMINAL_SAGA_STATES
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.modules.checkout.models import CheckoutSaga
from app.modules.checkout.saga import CheckoutSagaRunner
from app.modules.payments.dependencies import build_gateway
from app.modules.payments.gateway import PaymentGateway
from app.modules.payments.service import reconcile

log = get_logger()
BATCH = 200


def stuck_sagas(cutoff: datetime, now: datetime | None = None) -> Select[tuple[uuid.UUID, str]]:
    """
    Work list, oldest first. PERF: ix_checkout_sagas_live (partial: non-terminal rows only, a small set).
      - LIVE non-parked sagas untouched since `cutoff` (a crashed / timed-out request);
      - PAYMENT_PENDING sagas past their payment expiry (`deadline_at` = the intent's expires_at): reconcile them.
    """
    now = now or datetime.now(UTC)
    live = CheckoutSaga.state.not_in(sorted(TERMINAL_SAGA_STATES))
    parked = CheckoutSaga.state.in_(sorted(PARKED_SAGA_STATES))
    return (
        select(CheckoutSaga.id, CheckoutSaga.state)
        .where(live, or_(and_(~parked, CheckoutSaga.updated_at < cutoff), and_(parked, CheckoutSaga.deadline_at < now)))
        .order_by(CheckoutSaga.updated_at)
        .limit(BATCH)
    )


@dataclass(slots=True)
class RecoveryReport:
    examined: int = 0
    finished: dict[str, int] = field(default_factory=dict)  # terminal state -> count
    errors: int = 0
    reconciled: dict[str, int] = field(default_factory=dict)  # PAYMENT_PENDING: captured | timed_out | skipped


async def resume_stuck(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    runner: CheckoutSagaRunner | None = None,
    gateway: PaymentGateway | None = None,
) -> RecoveryReport:
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.CHECKOUT_STEP_STUCK_S)
    async with UnitOfWork(session_factory) as uow:
        rows = (await uow.session.execute(stuck_sagas(cutoff))).all()
    built = None if gateway is not None else build_gateway(settings)  # a per-run gateway owns a pool (the mock's)
    try:
        return await _resume(session_factory, settings, rows, gateway or built, runner)  # type: ignore[arg-type]
    finally:
        if built is not None:
            await built.aclose()


async def _resume(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    rows: Sequence[Any],
    gateway: PaymentGateway,
    runner: CheckoutSagaRunner | None,
) -> RecoveryReport:
    runner = runner or CheckoutSagaRunner(session_factory, settings, gateway=gateway)
    report = RecoveryReport(examined=len(rows))
    ids = [r.id for r in rows]
    for saga_id, state in rows:
        try:
            if state in PARKED_SAGA_STATES:
                effect = await reconcile(session_factory, gateway, saga_id)  # ask the provider before giving up
                report.reconciled[effect] = report.reconciled.get(effect, 0) + 1
            final = await runner.run(saga_id)
            report.finished[final.value] = report.finished.get(final.value, 0) + 1
        except Exception as exc:  # noqa: BLE001 - one bad saga never stops the batch; it is retried next run
            report.errors += 1
            log.warning("checkout.recovery_failed", saga_id=str(saga_id), error=type(exc).__name__)
    if ids:
        log.info(
            "checkout.recovery",
            examined=report.examined,
            finished=report.finished,
            reconciled=report.reconciled,
            errors=report.errors,
        )
    return report
