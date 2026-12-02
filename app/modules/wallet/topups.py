"""
PURPOSE:    Wallet top-ups (6b, ADR 0028): the customer adds money through the payment gateway (the mock:
            payments stay a simulation). A top-up is a payment intent with purpose TOPUP; its capture is credited to
            the wallet by the SAME payments consumer that serves checkout (exactly once), and a pending top-up past its
            deadline is reconciled with the provider (asked first, like checkout's payment timeout).
              create   key + amount -> top-up row + Idempotency-Key (scope wallet) -> provider intent (no transaction
                       open) -> intent row + the stored 202 answer
              outcome  CAPTURED -> one TOPUP ledger entry (key `topup:<id>`), CREDITED; FAILED -> FAILED
              reconcile PENDING past expires_at -> ask the provider: captured -> credit; else void -> EXPIRED
LAYER:      modules / wallet (application)
DEPENDS ON: wallet (ledger, models), payments (gateway, models), checkout.idempotency, static_data
USED BY:    wallet.router_customer, payments.consumer (purpose TOPUP), scheduler job `wallet.reconcile_topups`

RULES:
  - CAPTURE WINS (as for checkout, ADR 0022): money that arrives is ALWAYS credited, even after the top-up failed or
    expired on our side; it is never refunded or lost. The wallet limit is checked when the top-up is created, not
    when the money arrives.
  - Lock order: intent row -> top-up row -> wallet row (last).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope, IdempotencyStatus, PaymentEventType
from app.common.static_data.error_codes import ERROR_SPECS, ErrorCode
from app.common.static_data.payment_methods import PaymentStatus
from app.common.static_data.wallet import EntryKind, IntentPurpose, TopupStatus
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.responses import error_body
from app.core.uow import UnitOfWork
from app.messaging.outbox import current_trace_headers
from app.modules.checkout.idempotency import KEY_MAX, KEY_MIN, IdempotencyStore, request_hash
from app.modules.payments.dependencies import payment_gateway
from app.modules.payments.gateway import GatewayStatus, PaymentGateway, PaymentGatewayUnavailableError
from app.modules.payments.models import PaymentIntent
from app.modules.wallet.ledger import Ledger, WalletLimitExceededError
from app.modules.wallet.models import WalletTopup

log = get_logger()
SCOPE = IdempotencyScope.WALLET
_KEY_RE = re.compile(rf"^[A-Za-z0-9_\-]{{{KEY_MIN},{KEY_MAX}}}$")


def topup_view(topup: WalletTopup, intent: PaymentIntent | None) -> dict[str, Any]:
    return {
        "topup_id": str(topup.id),
        "amount_paise": topup.amount_paise,
        "status": topup.status,
        "payment": None
        if intent is None
        else {
            "intent_id": str(intent.id),
            "status": intent.status,
            "pay_url": intent.pay_url,
            "expires_at": intent.expires_at.isoformat(),
        },
    }


async def create_topup(
    container: AppContainer, customer_id: uuid.UUID, key: str, amount_paise: int
) -> tuple[int, dict[str, Any]]:
    """POST /wallet/topups (see module docstring). Same key + amount -> the stored answer."""
    s = container.settings
    if not _KEY_RE.match(key):
        raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
    if not s.WALLET_TOPUP_MIN_PAISE <= amount_paise <= s.WALLET_TOPUP_MAX_PAISE:
        raise InvalidInputError(f"A top-up is {s.WALLET_TOPUP_MIN_PAISE}-{s.WALLET_TOPUP_MAX_PAISE} paise.")
    body_hash = request_hash(SCOPE, {"op": "topup", "amount_paise": amount_paise})
    factory = container.session_factory
    async with UnitOfWork(factory) as uow:
        store = IdempotencyStore(uow.session)
        claim = await store.lookup(customer_id, SCOPE, key, body_hash)
        if claim.row is not None and claim.row.status == IdempotencyStatus.COMPLETED:
            assert claim.row.response_status is not None and claim.row.response_body is not None  # noqa: S101
            return claim.row.response_status, claim.row.response_body
        if claim.row is not None:
            topup_id = claim.row.resource_id  # a retry after a crash: resume at the provider call
        else:
            balance = await Ledger(uow.session, s).balance(customer_id)
            if balance + amount_paise > s.WALLET_MAX_BALANCE_PAISE:
                raise WalletLimitExceededError(f"A wallet may hold at most {s.WALLET_MAX_BALANCE_PAISE} paise.")
            topup = WalletTopup(
                id=uuid7(),
                customer_id=customer_id,
                amount_paise=amount_paise,
                status=TopupStatus.PENDING,
                expires_at=datetime.now(UTC) + timedelta(seconds=s.PAYMENT_TIMEOUT_S),
            )
            uow.session.add(topup)
            await uow.session.flush()
            ttl = timedelta(hours=s.IDEMPOTENCY_KEY_TTL_HOURS)
            if not await store.insert(customer_id, SCOPE, key, body_hash, topup.id, ttl):
                await uow.rollback()
                return await create_topup(container, customer_id, key, amount_paise)  # the winner's answer
            await uow.commit()
            topup_id = topup.id
    gateway = payment_gateway(container)
    try:
        handle = await gateway.create_intent(f"topup:{topup_id}", amount_paise)  # idempotent on the key
    except PaymentGatewayUnavailableError:
        return await _finish_unavailable(factory, topup_id)
    async with UnitOfWork(factory) as uow:
        topup_row = await uow.session.get(WalletTopup, topup_id)
        assert topup_row is not None  # noqa: S101
        intent = (
            await uow.session.scalars(select(PaymentIntent).where(PaymentIntent.wallet_topup_id == topup_id))
        ).one_or_none()
        if intent is None:
            intent = PaymentIntent(
                purpose=IntentPurpose.TOPUP,
                checkout_saga_id=None,
                wallet_topup_id=topup_id,
                customer_id=customer_id,
                amount_paise=amount_paise,
                gateway=gateway.name,
                gateway_ref=handle.ref,
                status=PaymentStatus.PENDING,
                pay_url=handle.pay_url,
                expires_at=topup_row.expires_at,
                trace_carrier=current_trace_headers(),
                event_version=0,
            )
            uow.session.add(intent)
            await uow.session.flush()
        body = {
            "success": True,
            "message": "Top-up pending",
            "data": topup_view(topup_row, intent),
            "meta": {},
            "errors": [],
        }
        await IdempotencyStore(uow.session).complete(topup_id, 202, body)
        await uow.commit()
    log.info("wallet.topup_created", topup_id=str(topup_id), amount_paise=amount_paise)
    return 202, body


async def _finish_unavailable(
    factory: async_sessionmaker[AsyncSession], topup_id: uuid.UUID
) -> tuple[int, dict[str, Any]]:
    """The provider is down: the top-up FAILS (nothing was charged) and the key stores the 503."""
    status, body = (
        ERROR_SPECS[ErrorCode.PAYMENT_GATEWAY_UNAVAILABLE].http_status,
        error_body(ErrorCode.PAYMENT_GATEWAY_UNAVAILABLE),
    )
    async with UnitOfWork(factory) as uow:
        topup = await uow.session.get(WalletTopup, topup_id, with_for_update=True)
        if topup is not None and topup.status == TopupStatus.PENDING:
            topup.status = TopupStatus.FAILED
        await IdempotencyStore(uow.session).complete(topup_id, status, body)
        await uow.commit()
    return status, body


async def topup_detail(session: AsyncSession, customer_id: uuid.UUID, topup_id: uuid.UUID) -> dict[str, Any]:
    topup = await session.get(WalletTopup, topup_id)
    if topup is None or topup.customer_id != customer_id:
        raise NotFoundError("Top-up not found")  # IDOR
    intent = (
        await session.scalars(select(PaymentIntent).where(PaymentIntent.wallet_topup_id == topup_id))
    ).one_or_none()
    return topup_view(topup, intent)


async def apply_topup_outcome(
    uow: UnitOfWork, settings: Settings, intent_id: uuid.UUID, event: PaymentEventType, failure_code: str | None
) -> str:
    """The payments consumer, for a TOPUP intent (inside its dedupe transaction). Idempotent; capture wins."""
    session = uow.session
    intent = (
        await session.scalars(
            select(PaymentIntent)
            .where(PaymentIntent.id == intent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()  # LOCK 1
    if intent is None or intent.wallet_topup_id is None:
        return "ignored"
    topup = (
        await session.scalars(
            select(WalletTopup)
            .where(WalletTopup.id == intent.wallet_topup_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()  # LOCK 2
    if event is PaymentEventType.CAPTURED:
        intent.status = PaymentStatus.CAPTURED
        return await _credit(uow, settings, topup)
    if intent.status == PaymentStatus.CAPTURED:
        return "ignored"  # capture wins over an older / reordered failure
    intent.status = PaymentStatus.FAILED
    intent.failure_code = failure_code
    if topup.status == TopupStatus.PENDING:
        topup.status = TopupStatus.FAILED
        return "failed"
    return "ignored"


async def _credit(uow: UnitOfWork, settings: Settings, topup: WalletTopup) -> str:
    if topup.status == TopupStatus.CREDITED:
        return "ignored"
    posted = await Ledger(uow.session, settings).post(  # LOCK 3 (last): the wallet row
        EntryKind.TOPUP,
        topup.customer_id,
        topup.amount_paise,
        key=f"topup:{topup.id}",
        reference_type="wallet_topup",
        reference_id=topup.id,
        actor_type="CUSTOMER",
        actor_id=topup.customer_id,
    )
    late = topup.status != TopupStatus.PENDING
    topup.status = TopupStatus.CREDITED
    topup.entry_id = posted.entry_id
    await uow.session.flush()
    if late:
        log.warning("wallet.topup_late_capture_credited", topup_id=str(topup.id))  # capture wins
    return "credited"


async def reconcile_topups(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, gateway: PaymentGateway, *, limit: int = 100
) -> dict[str, int]:
    """PENDING top-ups past their deadline: ask the provider first (no transaction open), then decide under locks."""
    counts = {"credited": 0, "expired": 0, "skipped": 0, "retry_later": 0}
    async with session_factory() as session:
        due = (
            await session.execute(
                select(
                    PaymentIntent.id, PaymentIntent.gateway_ref, PaymentIntent.gateway
                )  # PERF: ix_wallet_topups_pending
                .join(WalletTopup, WalletTopup.id == PaymentIntent.wallet_topup_id)
                .where(WalletTopup.status == TopupStatus.PENDING, WalletTopup.expires_at < datetime.now(UTC))
                .order_by(WalletTopup.expires_at)
                .limit(limit)
            )
        ).all()
    for intent_id, ref, gateway_name in due:
        if gateway_name != gateway.name:
            counts["skipped"] += 1  # the provider that holds it is not configured here (refunds have the same rule)
            continue
        try:
            seen = await gateway.status(ref)
            if seen.status is not GatewayStatus.CAPTURED:
                seen = await gateway.void(ref)  # CAPTURED here = paid in the meantime: credit it
        except PaymentGatewayUnavailableError:
            counts["retry_later"] += 1
            continue
        async with UnitOfWork(session_factory) as uow:
            if seen.status is GatewayStatus.CAPTURED:
                outcome = await apply_topup_outcome(uow, settings, intent_id, PaymentEventType.CAPTURED, None)
                counts["credited" if outcome == "credited" else "skipped"] += 1
            else:
                intent = await uow.session.get(PaymentIntent, intent_id, with_for_update=True)
                topup = (
                    await uow.session.get(WalletTopup, intent.wallet_topup_id, with_for_update=True) if intent else None
                )
                if intent is None or topup is None or topup.status != TopupStatus.PENDING:
                    counts["skipped"] += 1
                else:
                    intent.status = PaymentStatus.VOIDED
                    topup.status = TopupStatus.EXPIRED
                    counts["expired"] += 1
            await uow.commit()
    return counts
