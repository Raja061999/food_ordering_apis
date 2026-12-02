"""
PURPOSE:    The PayoutBank port (register a beneficiary, make a transfer, ask about a transfer) and its adapters
            (Phase 9c-2b-2, ADR 0046):
              - MockBank: the SIMULATED bank (local family: payments are simulated only, there is no real bank), with
                its own tables, its OWN connection pool and transactions (a bank's state never rolls back with
                ours), and switches for an outage, latency, refusals, PENDING transfers and lost answers;
              - DisabledBank: no bank (the cloud family until a real one exists): every call is "unavailable", so
                approved lines wait (alert RiderPayoutStuck) and account registration answers 503;
              - GuardedBank: circuit breaker + per-call timeout around any bank (every failure becomes
                BankUnavailableError; a fast fail while the breaker is open is BankCircuitOpenError: nothing sent).
LAYER:      modules / delivery (port + adapters)
DEPENDS ON: core.resilience (CircuitBreaker), delivery.models (the simulated bank's tables), OpenTelemetry API
USED BY:    delivery.payouts (registration at account set), delivery.payout_sender, infra.factory (one per family)

RULES:
  - a transfer is IDEMPOTENT ON ITS KEY (the payout line's id): the same key is the same transfer, whatever the
    retry; a caller that does not know whether a transfer happened asks (`transfer_status`) or sends the SAME key
    again, never a new one;
  - two exceptions, like the payment gateway: BankUnavailableError (no answer: retryable, the outcome is UNKNOWN for a
    transfer) and BankRejectedError (the bank answered no: permanent, never retried automatically);
  - the full account number reaches `register_beneficiary` once and is never stored, logged or put in a span; the
    holder's name is never logged.

HOW TO EXTEND: a real bank (RazorpayX payouts, a bank's own API) implements PayoutBank and is built by
app.infra.factory for its family; its webhook (transfer settled) calls payout_sender.settle_line like the job does.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from opentelemetry import trace
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.logging import get_logger
from app.core.resilience import CircuitBreaker, CircuitOpenError
from app.modules.delivery.models import MockBankBeneficiary, MockBankControl, MockBankTransfer

log = get_logger()
tracer = trace.get_tracer("app.delivery.bank")


class TransferState(StrEnum):
    """The bank's view of a transfer."""

    PENDING = "PENDING"  # accepted, not settled yet (NEFT batches): asked again later
    PROCESSED = "PROCESSED"  # the money moved
    FAILED = "FAILED"  # refused after acceptance (the account closed meanwhile, ...)


@dataclass(frozen=True, slots=True)
class TransferHandle:
    ref: str
    state: TransferState
    amount_paise: int
    failure_code: str | None = None


class BankUnavailableError(Exception):
    """The bank did not answer (down, timeout, breaker open): retryable; for a transfer the outcome is UNKNOWN."""


class BankCircuitOpenError(BankUnavailableError):
    """The breaker is open: the call was NOT made (nothing was sent), so a claimed line can be released."""


class BankRejectedError(Exception):
    """The bank ANSWERED and refused (invalid account, closed account, ...): permanent, never retried automatically."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PayoutBank(Protocol):
    name: str

    async def register_beneficiary(self, ifsc: str, account_number: str, holder_name: str) -> str:
        """Register where payouts go; returns the bank's beneficiary reference. The number is not kept by us."""
        ...

    async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
        """Pay `amount_paise` to the beneficiary. Idempotent on `key`: the same key returns the SAME transfer."""
        ...

    async def transfer_status(self, key: str) -> TransferHandle | None:
        """The transfer made with `key`, or None when the bank never received it (then sending it is safe)."""
        ...


# ---------------------------------------------------------------------------------------------- the simulated bank
class MockBank:
    """
    PATTERN:      Adapter (to a SIMULATED provider) behind the PayoutBank port.
    WHY:          The sender, the stuck checker and the failure path must be exercised end to end (paid, refused,
                  pending, outage, slow, the answer lost after the money moved) without a real bank; the mock behaves
                  like one: its own ledger and idempotency, its own transactions, reachable only through the port.
    HOW TO EXTEND: a real bank implements the same Protocol; `mock_bank_control` holds the switches (the dev router
                  PUT /debug/mock-bank/control sets them).
    USED BY:      infra.factory.LocalInfraFactory.payout_bank, the dev router (delivery.bank_dev_router), tests.
    """

    name = "mock"

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], *, engine: AsyncEngine | None = None) -> None:
        self.session_factory = session_factory
        self._engine = engine  # owned (standalone): disposed by aclose()

    @classmethod
    def standalone(cls, database_url: str, pool_size: int) -> MockBank:
        """The simulated bank with its OWN small pool, like the external system it imitates (the 5b-2 lesson: a mock
        sharing the app's pool deadlocks when every caller holds an app connection while it calls out)."""
        engine = create_async_engine(database_url, pool_size=pool_size, max_overflow=0, pool_pre_ping=True)
        return cls(async_sessionmaker(engine, expire_on_commit=False), engine=engine)

    async def aclose(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()

    async def _control(self, session: AsyncSession) -> MockBankControl | None:
        control = await session.get(MockBankControl, 1)
        if control is not None:
            if control.latency_ms:
                await asyncio.sleep(control.latency_ms / 1000)
            if control.down:
                raise BankUnavailableError("mock bank is down (mock_bank_control.down)")
        return control

    async def register_beneficiary(self, ifsc: str, account_number: str, holder_name: str) -> str:
        async with self.session_factory() as session, session.begin():
            control = await self._control(session)
            if control is not None and control.reject_accounts:
                raise BankRejectedError("INVALID_ACCOUNT")
            ref = f"mock_ben_{secrets.token_hex(12)}"
            # RULE: not even the simulated bank keeps the number (nor a hash of it: 9-18 digits are guessable)
            session.add(MockBankBeneficiary(ref=ref, ifsc=ifsc, last4=account_number[-4:]))
            return ref

    async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
        async with self.session_factory() as session, session.begin():
            control = await self._control(session)
            beneficiary = await session.get(MockBankBeneficiary, beneficiary_ref)
            if beneficiary is None:
                raise BankRejectedError("UNKNOWN_BENEFICIARY")
            if beneficiary.closed:
                status, failure = "FAILED", "ACCOUNT_CLOSED"
            elif control is not None and control.fail_transfers:
                status, failure = "FAILED", "TRANSFER_REFUSED"
            elif control is not None and control.hold_pending:
                status, failure = "PENDING", None
            else:
                status, failure = "PROCESSED", None
            await session.execute(
                insert(MockBankTransfer)
                .values(
                    ref=f"mock_tr_{secrets.token_hex(12)}",
                    idempotency_key=key,
                    beneficiary_ref=beneficiary_ref,
                    amount_paise=amount_paise,
                    status=status,
                    failure_code=failure,
                )
                .on_conflict_do_nothing(index_elements=["idempotency_key"])  # the bank's own idempotency
            )
            row = (await session.scalars(select(MockBankTransfer).where(MockBankTransfer.idempotency_key == key))).one()
            if row.amount_paise != amount_paise or row.beneficiary_ref != beneficiary_ref:
                raise BankRejectedError("KEY_REUSED")  # the same key for another transfer: a caller bug
            lose = control is not None and control.lose_answers
        if lose:  # committed: the money moved (or not), but the caller never hears it (a timeout on their side)
            raise BankUnavailableError("mock bank lost the answer (mock_bank_control.lose_answers)")
        return _handle(row)

    async def transfer_status(self, key: str) -> TransferHandle | None:
        async with self.session_factory() as session, session.begin():
            await self._control(session)
            row = (
                await session.scalars(select(MockBankTransfer).where(MockBankTransfer.idempotency_key == key))
            ).one_or_none()
            return None if row is None else _handle(row)


def _handle(row: MockBankTransfer) -> TransferHandle:
    return TransferHandle(row.ref, TransferState(row.status), row.amount_paise, row.failure_code)


class DisabledBank:
    """No bank configured (the cloud family: payouts are simulated only): every call is unavailable."""

    name = "disabled"

    async def register_beneficiary(self, ifsc: str, account_number: str, holder_name: str) -> str:
        raise BankUnavailableError("no payout bank configured")

    async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
        raise BankUnavailableError("no payout bank configured")

    async def transfer_status(self, key: str) -> TransferHandle | None:
        raise BankUnavailableError("no payout bank configured")


# ---------------------------------------------------------------------------------------------- the guard
class GuardedBank:
    """
    PATTERN:      Circuit Breaker (+ timeout) around the port (a Proxy with the same interface).
    WHY:          A slow or dead bank must not hold an account PUT for long or let a sender run burn its budget on
                  timeouts: each call is capped by PAYOUT_BANK_TIMEOUT_S and, after PAYOUT_BANK_BREAKER_FAILURES
                  consecutive failures, calls fail fast (BankCircuitOpenError: NOT sent) for
                  PAYOUT_BANK_BREAKER_RESET_S, then one trial call. A refusal is an answer: the bank is up.
    HOW TO EXTEND: one GuardedBank per bank per process (payout_bank(container); a job builds its own per run).
    USED BY:      delivery.payouts (registration), delivery.payout_sender; the same pattern as payments.GuardedGateway.
    """

    def __init__(self, inner: PayoutBank, breaker: CircuitBreaker, timeout_s: float) -> None:
        self.inner = inner
        self.breaker = breaker
        self.timeout_s = timeout_s
        self.name = inner.name

    async def _call(self, op: str, fn: Any, *args: Any) -> Any:
        # SAFETY: the span names the operation only: never an argument (the account number, the holder's name)
        with tracer.start_as_current_span(f"bank.{op}", attributes={"bank.name": self.name}):
            try:
                self.breaker.before_call()
            except CircuitOpenError as exc:
                raise BankCircuitOpenError(str(exc)) from exc
            try:
                async with asyncio.timeout(self.timeout_s):
                    result = await fn(*args)
            except BankRejectedError:
                self.breaker.record_success()
                raise
            except (TimeoutError, BankUnavailableError, OSError) as exc:
                self.breaker.record_failure()
                log.warning("delivery.bank_unavailable", bank=self.name, op=op, error=type(exc).__name__)
                raise BankUnavailableError(f"{self.name}.{op}: {type(exc).__name__}") from exc
            self.breaker.record_success()
            return result

    async def register_beneficiary(self, ifsc: str, account_number: str, holder_name: str) -> str:
        ref: str = await self._call("register_beneficiary", self.inner.register_beneficiary, ifsc, account_number,
                                    holder_name)  # fmt: skip
        return ref

    async def transfer(self, key: str, beneficiary_ref: str, amount_paise: int) -> TransferHandle:
        handle: TransferHandle = await self._call("transfer", self.inner.transfer, key, beneficiary_ref, amount_paise)
        return handle

    async def transfer_status(self, key: str) -> TransferHandle | None:
        handle: TransferHandle | None = await self._call("transfer_status", self.inner.transfer_status, key)
        return handle

    async def aclose(self) -> None:
        close = getattr(self.inner, "aclose", None)
        if close is not None:
            await close()


def build_bank(settings: Any) -> GuardedBank:
    """A NEW guarded bank of the infrastructure family in force. The caller owns it: `await bank.aclose()`."""
    from app.infra.factory import infra_factory  # noqa: PLC0415 - the factory imports this module

    return infra_factory(settings).payout_bank()


def payout_bank(container: Any) -> GuardedBank:
    """The process's bank (created on first use, then reused: one breaker per process)."""
    bank: GuardedBank | None = getattr(container, "payout_bank", None)
    if bank is None:
        bank = build_bank(container.settings)
        container.payout_bank = bank
    return bank
