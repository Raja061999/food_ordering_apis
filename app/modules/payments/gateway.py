"""
PURPOSE:    The PaymentGateway port (create an intent, read its status, void it; 6a: refund, refund status) and its
            adapters:
              - MockGateway: the simulated provider (dev / test), whose state lives in its own tables and its OWN
                transactions (a provider's state never rolls back with ours);
              - GuardedGateway: circuit breaker + per-call timeout around any gateway (every failure becomes
                PaymentGatewayUnavailableError).
LAYER:      modules / payments (port + adapters)
DEPENDS ON: core.resilience (CircuitBreaker), payments.models (mock tables), OpenTelemetry API
USED BY:    checkout.states (intent creation, void on compensation), payments.service (reconciliation),
            payments.dependencies (one guarded gateway per process)

HOW TO EXTEND: a real provider implements this Protocol (6a: payments.razorpay.RazorpayGateway) and is built by
app.infra.factory (Abstract Factory over INFRA_FAMILY); its signed webhook replaces the mock's dev notification. The
saga never changes. Vendor errors map to two exceptions: PaymentGatewayUnavailableError (retryable: nothing is known
to have happened) and PaymentGatewayRejectedError (the provider said no: a permanent answer).
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from opentelemetry import trace
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.logging import get_logger
from app.core.resilience import CircuitBreaker, CircuitOpenError
from app.modules.payments.models import MockGatewayControl, MockGatewayPayment, MockGatewayRefund

log = get_logger()
tracer = trace.get_tracer("app.payments")


class GatewayStatus(StrEnum):
    """The provider's view of a payment."""

    REQUIRES_PAYMENT = "REQUIRES_PAYMENT"
    CAPTURED = "CAPTURED"
    FAILED = "FAILED"
    VOIDED = "VOIDED"


@dataclass(frozen=True, slots=True)
class IntentHandle:
    ref: str
    status: GatewayStatus
    pay_url: str
    failure_code: str | None = None


class RefundState(StrEnum):
    """The provider's view of a refund."""

    PENDING = "PENDING"  # accepted, money not moved yet (Razorpay: pending): settle later (webhook / poll)
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class RefundHandle:
    ref: str
    state: RefundState
    amount_paise: int
    failure_code: str | None = None


class PaymentGatewayUnavailableError(Exception):
    """The provider did not answer (down, timeout, breaker open): retryable, nothing is known to have happened."""


class PaymentGatewayRejectedError(Exception):
    """The provider ANSWERED and refused (bad request, refund above the captured amount, ...): do not retry."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class PaymentGateway(Protocol):
    name: str

    async def create_intent(self, key: str, amount_paise: int) -> IntentHandle:
        """Idempotent on `key`: the same key returns the same intent."""
        ...

    async def status(self, ref: str) -> IntentHandle: ...

    async def void(self, ref: str) -> IntentHandle:
        """Cancel an unpaid intent. Returns the RESULTING status: CAPTURED means it was too late (capture wins)."""
        ...

    async def refund(self, key: str, ref: str, amount_paise: int) -> RefundHandle:
        """
        Refund `amount_paise` of the captured payment `ref`. Idempotent on `key`: the same key returns the SAME
        refund (a retry after a crash between the provider's answer and our commit never refunds twice).
        """
        ...

    async def refund_status(self, ref: str, refund_ref: str) -> RefundHandle: ...


class _MockRefunds:
    """MockGateway's refund half (kept apart for readability; same rules: own ledger, own transactions)."""

    session_factory: async_sessionmaker[AsyncSession]

    async def _behave(self, session: AsyncSession) -> None: ...  # pragma: no cover - provided by MockGateway

    async def refund(self, key: str, ref: str, amount_paise: int) -> RefundHandle:
        async with self.session_factory() as session, session.begin():
            await self._behave(session)
            payment = await session.get(MockGatewayPayment, ref, with_for_update=True)
            if payment is None:
                raise PaymentGatewayRejectedError("BAD_REQUEST_ERROR", f"unknown payment {ref}")
            existing = (
                await session.scalars(select(MockGatewayRefund).where(MockGatewayRefund.idempotency_key == key))
            ).one_or_none()
            if existing is not None:  # the provider's own idempotency: the same key, the same refund
                return _refund_handle(existing)
            if payment.status != "CAPTURED":
                raise PaymentGatewayRejectedError("BAD_REQUEST_ERROR", "the payment has not been captured")
            refunded = int(
                await session.scalar(
                    select(func.coalesce(func.sum(MockGatewayRefund.amount_paise), 0)).where(
                        MockGatewayRefund.payment_ref == ref, MockGatewayRefund.status == "PROCESSED"
                    )
                )
                or 0
            )
            if refunded + amount_paise > payment.amount_paise:
                raise PaymentGatewayRejectedError("BAD_REQUEST_ERROR", "the refund amount exceeds the captured amount")
            control = await session.get(MockGatewayControl, 1)
            status = "FAILED" if control is not None and control.refunds_fail else "PROCESSED"
            row = MockGatewayRefund(
                ref=f"mock_rf_{secrets.token_hex(12)}",
                payment_ref=ref,
                idempotency_key=key,
                amount_paise=amount_paise,
                status=status,
            )
            session.add(row)
            await session.flush()
            return _refund_handle(row)

    async def refund_status(self, ref: str, refund_ref: str) -> RefundHandle:
        async with self.session_factory() as session, session.begin():
            await self._behave(session)
            row = await session.get(MockGatewayRefund, refund_ref)
            if row is None or row.payment_ref != ref:
                raise PaymentGatewayRejectedError("BAD_REQUEST_ERROR", f"unknown refund {refund_ref}")
            return _refund_handle(row)


def _refund_handle(row: MockGatewayRefund) -> RefundHandle:
    state = RefundState.PROCESSED if row.status == "PROCESSED" else RefundState.FAILED
    return RefundHandle(row.ref, state, row.amount_paise, "refund_failed" if state is RefundState.FAILED else None)


class MockGateway(_MockRefunds):
    """
    PATTERN:      Adapter (to a simulated provider) behind the PaymentGateway port.
    WHY:          The saga, the consumer and the reconciliation must be exercised end to end (create, pay, fail,
                  void, outage, latency) without a real provider; the mock behaves like one: its own ledger, its own
                  idempotency, its own transactions, reachable only through the port.
    HOW TO EXTEND: real providers implement the same Protocol (Phase 6); `mock_gateway_control` simulates an outage
                  (`down`) or a slow provider (`latency_ms`) for demos and tests.
    USED BY:      payments.dependencies.payment_gateway (when PAYMENT_GATEWAY=mock), the dev router.
    """

    name = "mock"

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], pay_url_base: str, *, engine: AsyncEngine | None = None
    ) -> None:
        self.session_factory = session_factory
        self.pay_url_base = pay_url_base.rstrip("/")
        self._engine = engine  # owned (standalone): disposed by aclose()

    @classmethod
    def standalone(cls, database_url: str, pay_url_base: str, pool_size: int) -> MockGateway:
        """
        The mock with its OWN small connection pool, like the external system it imitates. Sharing the app's pool
        deadlocked under load: every checkout step holds one app connection while it calls the provider, and the mock
        then waited for a second one from the same exhausted pool (found by the 5b-2 benchmark: 20 concurrent ONLINE
        checkouts on a 10 + 10 pool -> provider "timeouts" -> breaker open).
        """
        engine = create_async_engine(database_url, pool_size=pool_size, max_overflow=0, pool_pre_ping=True)
        return cls(async_sessionmaker(engine, expire_on_commit=False), pay_url_base, engine=engine)

    async def aclose(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()

    def _url(self, ref: str) -> str:
        return f"{self.pay_url_base}/{ref}"

    async def _behave(self, session: AsyncSession) -> None:
        control = await session.get(MockGatewayControl, 1)
        if control is not None:
            if control.latency_ms:
                await asyncio.sleep(control.latency_ms / 1000)
            if control.down:
                raise PaymentGatewayUnavailableError("mock gateway is down (mock_gateway_control.down)")

    def _handle(self, row: MockGatewayPayment) -> IntentHandle:
        failure = "card_declined" if row.status == GatewayStatus.FAILED else None
        return IntentHandle(row.ref, GatewayStatus(row.status), self._url(row.ref), failure)

    async def create_intent(self, key: str, amount_paise: int) -> IntentHandle:
        async with self.session_factory() as session, session.begin():
            await self._behave(session)
            await session.execute(
                insert(MockGatewayPayment)
                .values(ref=f"mock_pi_{secrets.token_hex(12)}", idempotency_key=key, amount_paise=amount_paise)
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            row = (
                await session.scalars(select(MockGatewayPayment).where(MockGatewayPayment.idempotency_key == key))
            ).one()
            return self._handle(row)

    async def status(self, ref: str) -> IntentHandle:
        async with self.session_factory() as session, session.begin():
            await self._behave(session)
            row = await session.get(MockGatewayPayment, ref)
            if row is None:
                raise PaymentGatewayUnavailableError(f"unknown intent {ref}")
            return self._handle(row)

    async def void(self, ref: str) -> IntentHandle:
        async with self.session_factory() as session, session.begin():
            await self._behave(session)
            await session.execute(
                update(MockGatewayPayment)
                .where(MockGatewayPayment.ref == ref, MockGatewayPayment.status.in_(["REQUIRES_PAYMENT", "FAILED"]))
                .values(status="VOIDED", updated_at=text("now()"))
            )
            row = await session.get(MockGatewayPayment, ref, populate_existing=True)
            if row is None:
                raise PaymentGatewayUnavailableError(f"unknown intent {ref}")
            return self._handle(row)


class GuardedGateway:
    """
    PATTERN:      Circuit Breaker (+ timeout) around the port (a Proxy with the same interface).
    WHY:          A slow or dead provider must not tie up checkout requests and recovery runs: each call is capped by
                  PAYMENT_GATEWAY_TIMEOUT_S and, after PAYMENT_BREAKER_FAILURES consecutive failures, calls fail fast
                  for PAYMENT_BREAKER_RESET_S (then one trial call). The saga turns "unavailable" into a retry, then a
                  compensation (PAYMENT_GATEWAY_UNAVAILABLE) at intent creation, or "try again later" in recovery.
    HOW TO EXTEND: one GuardedGateway per provider per process (payments.dependencies keeps it on the container).
    USED BY:      payments.dependencies.payment_gateway; the same pattern as core.scanner.GuardedScanner.
    """

    def __init__(self, inner: PaymentGateway, breaker: CircuitBreaker, timeout_s: float) -> None:
        self.inner = inner
        self.breaker = breaker
        self.timeout_s = timeout_s
        self.name = inner.name

    async def _call(self, op: str, fn: object, *args: object) -> Any:
        with tracer.start_as_current_span(f"payment.{op}", attributes={"payment.gateway": self.name}):
            try:
                self.breaker.before_call()
            except CircuitOpenError as exc:
                raise PaymentGatewayUnavailableError(str(exc)) from exc
            try:
                async with asyncio.timeout(self.timeout_s):
                    result = await fn(*args)  # type: ignore[operator]
            except PaymentGatewayRejectedError:
                self.breaker.record_success()  # the provider answered: it is up (a refusal is not an outage)
                raise
            except (TimeoutError, PaymentGatewayUnavailableError, OSError) as exc:
                self.breaker.record_failure()
                log.warning("payment.gateway_unavailable", gateway=self.name, op=op, error=type(exc).__name__)
                raise PaymentGatewayUnavailableError(f"{self.name}.{op}: {type(exc).__name__}") from exc
            self.breaker.record_success()
            return result

    async def create_intent(self, key: str, amount_paise: int) -> IntentHandle:
        result: IntentHandle = await self._call("create_intent", self.inner.create_intent, key, amount_paise)
        return result

    async def status(self, ref: str) -> IntentHandle:
        result: IntentHandle = await self._call("status", self.inner.status, ref)
        return result

    async def void(self, ref: str) -> IntentHandle:
        result: IntentHandle = await self._call("void", self.inner.void, ref)
        return result

    async def refund(self, key: str, ref: str, amount_paise: int) -> RefundHandle:
        result: RefundHandle = await self._call("refund", self.inner.refund, key, ref, amount_paise)
        return result

    async def refund_status(self, ref: str, refund_ref: str) -> RefundHandle:
        result: RefundHandle = await self._call("refund_status", self.inner.refund_status, ref, refund_ref)
        return result

    async def aclose(self) -> None:
        """Release what the adapter owns (the mock's pool; Razorpay's HTTP client)."""
        close = getattr(self.inner, "aclose", None)
        if close is not None:
            await close()
