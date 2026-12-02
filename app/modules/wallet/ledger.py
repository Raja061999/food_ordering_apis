"""
PURPOSE:    The ONE way money moves in a wallet (6b, ADR 0028): `Ledger.post()` writes one ledger entry with its two
            lines (the customer's account and the matching system account, summing to 0) and moves the customer's
            stored balance, under that account's row lock, in the CALLER's transaction. Reads: balance, statement.
LAYER:      modules / wallet (domain + persistence)
DEPENDS ON: SQLAlchemy, wallet.models, static_data.wallet, core (config, exceptions)
USED BY:    wallet (topups, adjustments, service, reconciliation), checkout.states (wallet step + reversal),
            payments.refunds (refund to wallet), customers deletion port

RULES:
  - Idempotent: the entry's key is UNIQUE; the key is checked before the lock (cheap replay) and again under it (a
    duplicate that waited finds the winner's entry). A replay returns the existing entry and moves nothing.
  - A debit below 0 raises InsufficientWalletBalanceError (and the CHECK would refuse it anyway); a credit above
    `max_balance` (when given) raises WalletLimitExceededError.
  - LOCK: only the CUSTOMER account row (`FOR UPDATE`, bounded by WALLET_LOCK_TIMEOUT_MS -> 503 WALLET_BUSY). System
    accounts are never locked (their balance is derived), so wallet traffic of different customers never contends.
    The wallet row is always the LAST lock a transaction takes (CONCURRENCY.md).
  - The database enforces the rest: entries / lines are append-only, and an entry whose lines do not sum to 0 cannot
    commit (deferred constraint trigger).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, literal, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7
from app.common.static_data.error_codes import ErrorCode
from app.common.static_data.wallet import ENTRY_SYSTEM_ACCOUNT, AccountKind, EntryKind
from app.core.config import Settings
from app.core.exceptions import AppError, ConflictError, ServiceUnavailableError
from app.core.logging import get_logger
from app.modules.wallet.models import LedgerEntry, LedgerLine, WalletAccount

log = get_logger()
LOCK_NOT_AVAILABLE = "55P03"


class InsufficientWalletBalanceError(ConflictError):
    code = ErrorCode.INSUFFICIENT_WALLET_BALANCE


class WalletLimitExceededError(AppError):
    code = ErrorCode.WALLET_LIMIT_EXCEEDED


class WalletBusyError(ServiceUnavailableError):
    """The wallet row lock was not granted in time (retryable: nothing was written)."""

    code = ErrorCode.WALLET_BUSY


@dataclass(frozen=True, slots=True)
class Posted:
    entry_id: uuid.UUID
    balance_after_paise: int
    replayed: bool


@dataclass(frozen=True, slots=True)
class Movement:
    """One line of a customer's statement."""

    entry_id: uuid.UUID
    kind: str
    amount_paise: int  # signed, from the customer's point of view
    reference_type: str
    reference_id: uuid.UUID
    memo: str | None
    created_at: datetime


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    state = getattr(orig, "sqlstate", None) or getattr(getattr(orig, "__cause__", None), "sqlstate", None)
    return str(state) if state else None


class Ledger:
    """Post and read wallet money (see module docstring). The caller owns COMMIT."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    # ------------------------------------------------------------------ reads
    async def balance(self, customer_id: uuid.UUID) -> int:
        """No lock: a display / pre-check value (post() re-checks under the lock). PERF: uq_wallet_accounts_customer."""
        value = await self.session.scalar(
            select(WalletAccount.balance_paise).where(WalletAccount.customer_id == customer_id)
        )
        return int(value or 0)

    async def statement(
        self, customer_id: uuid.UUID, *, limit: int, before: tuple[datetime, uuid.UUID] | None = None
    ) -> list[Movement]:
        """Newest first. PERF: ix_ledger_entries_customer_created range + the entry's customer line (entry index)."""
        stmt = (
            select(LedgerEntry, LedgerLine.amount_paise)
            .join(LedgerLine, LedgerLine.entry_id == LedgerEntry.id)
            .join(WalletAccount, WalletAccount.id == LedgerLine.account_id)
            .where(LedgerEntry.customer_id == customer_id, WalletAccount.customer_id == customer_id)
        )
        if before is not None:
            stmt = stmt.where(
                tuple_(LedgerEntry.created_at, LedgerEntry.id) < tuple_(literal(before[0]), literal(before[1]))
            )
        stmt = stmt.order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc()).limit(limit)
        return [
            Movement(e.id, e.kind, int(amount), e.reference_type, e.reference_id, e.memo, e.created_at)
            for e, amount in (await self.session.execute(stmt)).all()
        ]

    async def entry_by_key(self, key: str) -> LedgerEntry | None:
        """PERF: uq_ledger_entries_idempotency_key."""
        return (await self.session.scalars(select(LedgerEntry).where(LedgerEntry.idempotency_key == key))).one_or_none()

    # ------------------------------------------------------------------ the one write
    async def post(
        self,
        kind: EntryKind,
        customer_id: uuid.UUID,
        amount_paise: int,
        *,
        key: str,
        reference_type: str,
        reference_id: uuid.UUID,
        actor_type: str,
        actor_id: uuid.UUID | None = None,
        memo: str | None = None,
        max_balance_paise: int | None = None,
    ) -> Posted:
        """
        Move `amount_paise` (signed: + credit, - debit) on the customer's wallet, with the matching system line.
        Raises InsufficientWalletBalanceError / WalletLimitExceededError / WalletBusyError; nothing is written then.
        """
        if amount_paise == 0:
            raise ValueError("a ledger entry moves money")
        existing = await self.entry_by_key(key)  # STEP 1: cheap replay, before queueing on the lock
        if existing is not None:
            return Posted(existing.id, await self.balance(customer_id), replayed=True)
        account = await self._lock_account(customer_id)  # STEP 2: LOCK the customer's wallet row (last lock)
        existing = await self.entry_by_key(key)  # STEP 3: a duplicate that waited finds the winner's entry
        if existing is not None:
            return Posted(existing.id, account.balance_paise, replayed=True)
        after = account.balance_paise + amount_paise
        if after < 0:
            raise InsufficientWalletBalanceError(
                f"The wallet holds {account.balance_paise} paise; {-amount_paise} were needed."
            )
        if amount_paise > 0 and max_balance_paise is not None and after > max_balance_paise:
            raise WalletLimitExceededError(f"A wallet may hold at most {max_balance_paise} paise.")
        system_id = await self.session.scalar(  # PERF: uq_wallet_accounts_code (never locked)
            select(WalletAccount.id).where(WalletAccount.code == ENTRY_SYSTEM_ACCOUNT[kind].value)
        )
        if system_id is None:  # pragma: no cover - seeded by migration 0025
            raise RuntimeError(f"system account {ENTRY_SYSTEM_ACCOUNT[kind]} missing")
        entry = LedgerEntry(
            id=uuid7(),
            kind=kind.value,
            idempotency_key=key,
            customer_id=customer_id,
            amount_paise=abs(amount_paise),
            reference_type=reference_type,
            reference_id=reference_id,
            actor_type=actor_type,
            actor_id=actor_id,
            memo=memo,
        )
        self.session.add(entry)
        await self.session.flush()
        self.session.add_all(  # the two lines of a double entry: they sum to 0 (checked by the DB at COMMIT)
            [
                LedgerLine(id=uuid7(), entry_id=entry.id, account_id=account.id, amount_paise=amount_paise),
                LedgerLine(id=uuid7(), entry_id=entry.id, account_id=system_id, amount_paise=-amount_paise),
            ]
        )
        account.balance_paise = after
        account.updated_at = func.now()
        await self.session.flush()
        log.info("wallet.posted", kind=kind.value, entry_id=str(entry.id), amount_paise=amount_paise)
        return Posted(entry.id, after, replayed=False)

    async def _lock_account(self, customer_id: uuid.UUID) -> WalletAccount:
        """The customer's wallet row FOR UPDATE, created on first use (INSERT ... ON CONFLICT DO NOTHING first)."""
        # Value is an int from validated settings, never user input.
        await self.session.execute(text(f"SET LOCAL lock_timeout = '{int(self.settings.WALLET_LOCK_TIMEOUT_MS)}ms'"))
        await self.session.execute(
            insert(WalletAccount)
            .values(id=uuid7(), kind=AccountKind.CUSTOMER.value, customer_id=customer_id, balance_paise=0)
            .on_conflict_do_nothing(index_elements=["customer_id"], index_where=text("customer_id IS NOT NULL"))
        )
        try:
            return (
                await self.session.scalars(
                    select(WalletAccount)
                    .where(WalletAccount.customer_id == customer_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).one()
        except DBAPIError as exc:
            if _sqlstate(exc) == LOCK_NOT_AVAILABLE:
                log.warning("wallet.lock_timeout")
                raise WalletBusyError() from exc
            raise
