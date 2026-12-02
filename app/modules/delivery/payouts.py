"""
PURPOSE:    Rider payouts at an outlet (Phase 9c-2b-1, ADR 0045): a rider's payout account (IFSC + last 4 digits:
            the full number is never stored), payout batches (draft -> approve by ANOTHER person, or cancel / expire),
            the payout rows in the earnings ledger and the pay period they close, and the reads (an outlet's batches,
            one batch with its lines, a rider's own payouts).
LAYER:      modules / delivery (application + domain)
DEPENDS ON: delivery (models, errors, events, earnings.outlet_rider, bank), checkout.idempotency, audit, rbac
USED BY:    delivery.router_payouts, delivery.router_rider (GET /rider/payouts), delivery.pay_jobs (expiry)

THE BANK (9c-2b-2, ADR 0046): this module calls it ONCE, to register an account (set_account hands the full number
to PayoutBank.register_beneficiary and keeps only the bank's reference). Sending approved lines and the bank's
answers are delivery.payout_sender's.

DRAFT (rider_pay:payout_draft; Idempotency-Key, subject = the outlet):
  - LOCK 1: the batch row is INSERTed first: a second draft of the same outlet waits on the partial unique index
    uq_rider_payout_batches_outlet_draft until the first commits, then 409 RIDER_PAYOUT_DRAFT_EXISTS;
  - LOCK 2: the outlet's riders (home outlet) with at least RIDER_PAYOUT_MIN_PAISE, FOR UPDATE in id order, at most
    PAYOUT_BATCH_MAX_LINES (inactive riders too: a rider who left is still owed their pay);
  - a rider is LISTED only with a payout account the bank registered (9c-2b-2), no refused transfer since it was
    entered, unchanged for RIDER_PAYOUT_ACCOUNT_HOLD_HOURS; the others come back in `skipped` (NO_ACCOUNT /
    ACCOUNT_NOT_REGISTERED / ACCOUNT_FAILED / ACCOUNT_ON_HOLD). Nobody listed -> 409 RIDER_PAYOUT_NOTHING_TO_PAY;
  - each listed rider: a line for the WHOLE balance (with a snapshot of the account), a PAYOUT ledger row of -balance
    (stamped with the period it closes), then the rider row: balance 0, a NEW pay period with earned / deducted 0.
    Set-based: 4 writes whatever the number of riders (lines, ledger rows, riders, the batch's totals).
APPROVE (rider_pay:payout_approve): the batch row locked; DRAFT, not past expires_at, `version` as seen; never the
  drafter (403, CHECK four_eyes), never a rider paid by the batch (403 RIDER_REVIEW_SELF); a total above
  RIDER_PAYOUT_LARGE_BATCH_PAISE also needs rider_pay:payout_approve_large. The lines become APPROVED (the money
  already left the balances at the draft); the RiderPayoutApproved event starts the sender (payout_sender).
CANCEL (rider_pay:payout_draft, a note): a DRAFT (even one past expires_at the job has not reached yet): every line's
  money given back (a PAYOUT_REVERSAL row each, in the rider's CURRENT period: the closed period's deduction cap is
  not restored, which only ever favours the rider), the lines REVERSED. EXPIRY (job delivery.payouts_expire) does the
  same with no actor.
LOCK ORDER: batch row -> rider rows (id order, all at once). No path locks a rider and then a batch
  (docs/CONCURRENCY.md).
PII: the account holder's name is personal data: never logged, not in the audit snapshot, not in events. The full
  account number is validated and dropped in the request; events carry ids and amounts only.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import orjson
from sqlalchemy import ARRAY, Table, Uuid, bindparam, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope
from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.rider_pay import (
    PAYOUT_BATCH_MAX_LINES,
    PAYOUT_EXPIRE_MAX_BATCHES,
    PAYOUT_LIST_MAX,
    RIDER_PAYOUT_APPROVED,
    RIDER_PAYOUT_CANCELLED,
    RIDER_PAYOUT_DRAFTED,
    EarningKind,
    PayoutBatchStatus,
    PayoutLineStatus,
    PayoutSkipReason,
)
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.metrics import RIDER_PAYOUT_PAISE, RIDER_PAYOUTS
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.checkout.idempotency import (
    KEY_MAX,
    KEY_MIN,
    IdempotencyInProgressError,
    IdempotencyStore,
    request_hash,
)
from app.modules.delivery.bank import BankRejectedError, BankUnavailableError, payout_bank
from app.modules.delivery.earnings import outlet_rider
from app.modules.delivery.errors import (
    PayoutAccountRejectedError,
    PayoutBankUnavailableError,
    PayoutDraftExistsError,
    PayoutExpiredError,
    PayoutLargeError,
    PayoutNotDraftError,
    PayoutNothingToPayError,
    PayoutSelfApprovalError,
    PayoutStaleError,
    RiderReviewSelfError,
)
from app.modules.delivery.events import payout_batch_event
from app.modules.delivery.models import (
    Rider,
    RiderEarningEntry,
    RiderPayoutAccount,
    RiderPayoutBatch,
    RiderPayoutLine,
)
from app.modules.rbac.effective import EffectivePermissions

log = get_logger()
SCOPE = IdempotencyScope.RIDER_PAY
B = PayoutBatchStatus
L = PayoutLineStatus
_KEY_RE = re.compile(rf"^[A-Za-z0-9_-]{{{KEY_MIN},{KEY_MAX}}}$")
_IDS = ARRAY(Uuid())
LEDGER = cast(Table, RiderEarningEntry.__table__)  # set-based inserts (Core); the ORM class: the read model


def _check_key(key: str) -> None:
    if not _KEY_RE.match(key):
        raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")


def _native(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = orjson.loads(orjson.dumps(data, default=str))  # asyncpg's UUID class: as a string
    return out


BATCH_FIELDS = (
    "id", "outlet_id", "status", "total_paise", "line_count", "created_by", "decided_by", "decided_at", "expires_at",
    "note", "version", "created_at", "paid_count", "paid_paise", "failed_count", "failed_paise", "completed_at",
)  # fmt: skip


def batch_data(b: RiderPayoutBatch) -> dict[str, Any]:
    """A batch's response data (JSON-native: it is also the stored Idempotency-Key answer)."""
    return _native({f: getattr(b, f) for f in BATCH_FIELDS})


# ---------------------------------------------------------------------------------------------- the plan (pure)
@dataclass(frozen=True, slots=True)
class Candidate:
    """A locked rider with at least the minimum balance, and their account (None: no account)."""

    rider_id: uuid.UUID
    admin_user_id: uuid.UUID
    balance_paise: int
    account: dict[str, Any] | None  # ifsc, last4, holder_name, changed_at, beneficiary_ref (None: not registered)
    account_settled: bool  # unchanged for RIDER_PAYOUT_ACCOUNT_HOLD_HOURS (DB clock)
    account_failed: bool = False  # 9c-2b-2: the bank refused a transfer to it since it was entered


@dataclass(slots=True)
class PayoutPlan:
    lines: list[Candidate] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)  # rider_id, balance_paise, reason

    @property
    def total_paise(self) -> int:
        return sum(c.balance_paise for c in self.lines)


def plan_payout(candidates: list[Candidate], min_paise: int) -> PayoutPlan:
    """Who a draft pays (their whole balance) and who it skips, and why. PURE (the riders are locked by the caller)."""
    plan = PayoutPlan()
    for c in candidates:
        if c.balance_paise < min_paise:
            continue  # the query already filters; a guard, not a reason
        reason: PayoutSkipReason | None = None
        if c.account is None:
            reason = PayoutSkipReason.NO_ACCOUNT
        elif c.account.get("beneficiary_ref") is None:
            reason = PayoutSkipReason.ACCOUNT_NOT_REGISTERED  # entered before the bank step: nothing to pay it with
        elif c.account_failed:
            reason = PayoutSkipReason.ACCOUNT_FAILED  # sending again would hit the same dead account
        elif not c.account_settled:
            reason = PayoutSkipReason.ACCOUNT_ON_HOLD
        if reason is None:
            plan.lines.append(c)
        else:
            plan.skipped.append({"rider_id": c.rider_id, "balance_paise": c.balance_paise, "reason": reason.value})
    return plan


# ---------------------------------------------------------------------------------------------- SQL
PAYABLE = text("""
SELECT r.id, r.admin_user_id, r.earnings_balance_paise AS balance,
       a.ifsc, a.last4, a.holder_name, a.changed_at, a.beneficiary_ref, a.failed_at IS NOT NULL AS failed,
       coalesce(a.changed_at <= now() - make_interval(hours => :hold), false) AS settled
FROM riders r
LEFT JOIN rider_payout_accounts a ON a.rider_id = r.id
WHERE r.home_outlet_id = :o AND r.earnings_balance_paise >= :min
ORDER BY r.id
LIMIT :n
FOR UPDATE OF r
""").bindparams(bindparam("o", type_=Uuid()))

# the money leaves the balance and the period closes (each rider is in the batch once: UNIQUE (batch_id, rider_id))
CLOSE_PERIOD = text("""
UPDATE riders r
SET earnings_balance_paise = r.earnings_balance_paise - l.amount_paise,
    earned_period_paise = 0, deducted_period_paise = 0, pay_period = r.pay_period + 1,
    version = r.version + 1, updated_at = now()
FROM rider_payout_lines l
WHERE l.batch_id = :b AND r.id = l.rider_id
""").bindparams(bindparam("b", type_=Uuid()))

# a cancelled / expired line's money back, in the rider's CURRENT period (no period change)
GIVE_BACK = text("""
UPDATE riders r
SET earnings_balance_paise = r.earnings_balance_paise + l.amount_paise, version = r.version + 1, updated_at = now()
FROM rider_payout_lines l
WHERE l.batch_id = :b AND r.id = l.rider_id
""").bindparams(bindparam("b", type_=Uuid()))

LOCK_RIDERS = text("SELECT id FROM riders WHERE id = ANY(:ids) ORDER BY id FOR UPDATE").bindparams(
    bindparam("ids", type_=_IDS)
)

PAID_BY_BATCH = text("SELECT 1 FROM rider_payout_lines WHERE batch_id = :b AND rider_admin_user_id = :u").bindparams(
    bindparam("b", type_=Uuid()), bindparam("u", type_=Uuid())
)

LINES_OF = text("""
SELECT l.id, l.rider_id, a.name AS rider_name, l.amount_paise, l.status, l.ifsc, l.last4, l.holder_name,
       l.account_changed_at, l.created_at, l.attempts, l.sent_at, l.bank_ref, l.failure_code, l.settled_at
FROM rider_payout_lines l
JOIN riders r ON r.id = l.rider_id
JOIN admin_users a ON a.id = r.admin_user_id
WHERE l.batch_id = :b
ORDER BY l.rider_id
""").bindparams(bindparam("b", type_=Uuid()))

MY_LINES = text("""
SELECT l.id, l.batch_id, b.status AS batch_status, l.amount_paise, l.status, l.ifsc, l.last4, l.created_at,
       b.decided_at, l.settled_at, l.failure_code
FROM rider_payout_lines l JOIN rider_payout_batches b ON b.id = l.batch_id
WHERE l.rider_id = :r
ORDER BY l.created_at DESC, l.id DESC
LIMIT :n
""").bindparams(bindparam("r", type_=Uuid()))


async def _lines(session: AsyncSession, batch_id: uuid.UUID) -> list[Any]:
    return list((await session.execute(select(RiderPayoutLine).where(RiderPayoutLine.batch_id == batch_id))).scalars())


async def _give_back(session: AsyncSession, batch: RiderPayoutBatch, actor_id: uuid.UUID | None) -> int:
    """
    Every line's money back (the caller holds the batch row): LOCK the riders (id order, all at once), a
    PAYOUT_REVERSAL row per line (UNIQUE (payout_line_id, kind): never twice), the balances, the lines REVERSED.
    Returns the total given back. 5 statements whatever the number of lines.
    """
    lines = await _lines(session, batch.id)
    await session.execute(LOCK_RIDERS, {"ids": sorted({ln.rider_id for ln in lines}, key=str)})
    if lines:
        await session.execute(
            insert(LEDGER),
            [
                {
                    "id": uuid7(),
                    "rider_id": ln.rider_id,
                    "outlet_id": batch.outlet_id,
                    "kind": EarningKind.PAYOUT_REVERSAL.value,
                    "amount_paise": ln.amount_paise,
                    "payout_line_id": ln.id,
                    "actor_id": actor_id,
                }
                for ln in lines
            ],
        )
    await session.execute(GIVE_BACK, {"b": batch.id})
    await session.execute(
        update(RiderPayoutLine)
        .where(RiderPayoutLine.batch_id == batch.id)
        .values(status=L.REVERSED.value, updated_at=func.now())
        .execution_options(synchronize_session=False)
    )
    return sum(ln.amount_paise for ln in lines)


# ---------------------------------------------------------------------------------------------- the desk
@dataclass(frozen=True, slots=True)
class AccountRequest:
    holder_name: str
    ifsc: str
    account_number: str  # validated by the schema; ONLY its last 4 digits survive this request


class RiderPayouts:
    """An outlet's payout accounts and payout batches (see module docstring)."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, permissions: EffectivePermissions
    ) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor
        self.permissions = permissions
        self._row: RiderPayoutBatch | None = None  # the batch locked by approve / cancel
        self._expired = False
        self._data: dict[str, Any] = {}  # the answer built inside the audited (committing) step

    def can(self, permission: Permission, outlet_id: uuid.UUID) -> bool:
        return self.permissions.allows(permission, str(outlet_id))

    # ------------------------------------------------------------------ snapshots (audit: never the holder's name)
    async def _snap_account(self, rider_id: uuid.UUID) -> dict[str, Any] | None:
        a = await self.uow.session.get(RiderPayoutAccount, rider_id, populate_existing=True)
        if a is None:
            return None
        registered = a.beneficiary_ref is not None
        return {"ifsc": a.ifsc, "last4": a.last4, "changed_by": a.changed_by, "registered": registered,
                "version": a.version}  # fmt: skip

    async def _snap_batch(self, batch_id: uuid.UUID) -> dict[str, Any] | None:
        b = await self.uow.session.get(RiderPayoutBatch, batch_id, populate_existing=True)
        if b is None:
            return None
        return {"status": b.status, "total_paise": b.total_paise, "line_count": b.line_count, "version": b.version}

    async def _remember(self, subject_id: uuid.UUID, key: str, digest: str, status: int, data: dict[str, Any]) -> None:
        """The answer, stored with the change it names (same transaction). A same-key twin that won meanwhile ->
        409 IDEMPOTENCY_IN_PROGRESS (retry: the replay answers)."""
        self._data = data
        ttl = timedelta(hours=self.settings.IDEMPOTENCY_KEY_TTL_HOURS)
        if not await IdempotencyStore(self.uow.session).staff_insert_completed(
            self.actor.subject_id, SCOPE, subject_id, key, digest, status, data, ttl
        ):
            raise IdempotencyInProgressError()

    async def _replay(self, subject_id: uuid.UUID, key: str, digest: str) -> dict[str, Any] | None:
        claim = await IdempotencyStore(self.uow.session).staff_lookup(
            self.actor.subject_id, SCOPE, subject_id, key, digest
        )
        if claim.row is None:
            return None
        await self.uow.rollback()  # a replay: nothing written, no audit row
        assert claim.row.response_body is not None  # noqa: S101 - born COMPLETED
        return dict(claim.row.response_body)

    # ------------------------------------------------------------------ payout accounts
    @audit_log(
        "rider_pay.payout_account.set", entity="rider_payout_account", entity_arg="rider_id", snapshot="_snap_account"
    )
    async def set_account(
        self, *, outlet_id: uuid.UUID, rider_id: uuid.UUID, req: AccountRequest
    ) -> RiderPayoutAccount:
        """
        Create or replace the rider's account (one statement: INSERT ... ON CONFLICT DO UPDATE). EVERY call restarts
        the hold (changed_at = now): the full number is not stored, so "the same account" cannot be told apart from
        another account with the same IFSC and last 4 digits. Never your own (403; CHECK not_the_rider).
        9c-2b-2: the bank registers the account FIRST (the only time the full number leaves this request); its
        reference is stored and an earlier refusal is cleared. No answer -> 503 RIDER_PAYOUT_BANK_UNAVAILABLE, a
        refusal -> 422 RIDER_PAYOUT_ACCOUNT_REJECTED: nothing is saved either way. The call is made before any write
        (no row lock is held while the bank answers; the request's connection is, for at most PAYOUT_BANK_TIMEOUT_S).
        A registration whose answer is lost leaves an unused beneficiary at the bank: harmless (nothing points at it).
        """
        session = self.uow.session
        rider = await outlet_rider(session, outlet_id, rider_id)
        if rider.admin_user_id == self.actor.subject_id:
            raise RiderReviewSelfError("You cannot set your own payout account.")
        try:
            ref = await payout_bank(self.container).register_beneficiary(req.ifsc, req.account_number, req.holder_name)
        except BankUnavailableError:
            RIDER_PAYOUTS.labels(event="account_bank_unavailable").inc()
            raise PayoutBankUnavailableError() from None
        except BankRejectedError as exc:
            RIDER_PAYOUTS.labels(event="account_rejected").inc()
            log.info("delivery.payout_account_rejected", rider_id=str(rider.id), bank_code=exc.code)
            raise PayoutAccountRejectedError(data={"bank_code": exc.code}) from None
        last4 = req.account_number[-4:]
        values = {
            "holder_name": req.holder_name,
            "ifsc": req.ifsc,
            "last4": last4,
            "changed_by": self.actor.subject_id,
            "changed_at": func.now(),
            "updated_at": func.now(),
            "beneficiary_ref": ref,
            "failed_at": None,
            "failure_code": None,
        }
        stmt = pg_insert(RiderPayoutAccount).values(
            rider_id=rider.id, rider_admin_user_id=rider.admin_user_id, version=1, **values
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["rider_id"], set_={**values, "version": RiderPayoutAccount.version + 1}
        )
        await session.execute(stmt)
        account = await session.get(RiderPayoutAccount, rider.id, populate_existing=True)
        assert account is not None  # noqa: S101 - just written
        RIDER_PAYOUTS.labels(event="account_set").inc()
        log.info("delivery.payout_account_set", rider_id=str(rider.id), version=account.version)  # no name, no digits
        return account

    async def account(self, outlet_id: uuid.UUID, rider_id: uuid.UUID) -> RiderPayoutAccount | None:
        rider = await outlet_rider(self.uow.session, outlet_id, rider_id)
        return await self.uow.session.get(RiderPayoutAccount, rider.id)

    def on_hold_until(self, account: RiderPayoutAccount) -> Any:
        return account.changed_at + timedelta(hours=self.settings.RIDER_PAYOUT_ACCOUNT_HOLD_HOURS)

    # ------------------------------------------------------------------ draft
    async def draft(self, *, outlet_id: uuid.UUID, key: str) -> tuple[dict[str, Any], bool]:
        """A new draft, or the first answer for this Idempotency-Key. Returns (data, replayed)."""
        _check_key(key)
        digest = request_hash(SCOPE, {"op": "payout.draft", "outlet_id": str(outlet_id)})
        replay = await self._replay(outlet_id, key, digest)
        if replay is not None:
            return replay, True
        await self._draft(outlet_id=outlet_id, key=key, digest=digest)
        return self._data, False

    @audit_log("rider_pay.payout.draft", entity="rider_payout_batch", entity_arg=None, snapshot="_snap_batch")
    async def _draft(self, *, outlet_id: uuid.UUID, key: str, digest: str) -> RiderPayoutBatch:
        session = self.uow.session
        s = self.settings
        batch = RiderPayoutBatch(
            id=uuid7(),
            outlet_id=outlet_id,
            status=B.DRAFT.value,
            created_by=self.actor.subject_id,
            expires_at=func.now() + timedelta(hours=s.RIDER_PAYOUT_DRAFT_EXPIRY_HOURS),
        )
        try:  # LOCK 1: the outlet's draft slot (a concurrent draft waits on the partial unique index, then 409s)
            async with session.begin_nested():
                session.add(batch)
                await session.flush()
        except IntegrityError as exc:
            if "uq_rider_payout_batches_outlet_draft" in str(exc.orig):
                raise PayoutDraftExistsError() from None
            raise NotFoundError("Outlet not found") from None  # the outlet FK (a global role, an unknown outlet id)
        rows = (
            await session.execute(  # LOCK 2: the riders, id order, all at once
                PAYABLE,
                {"o": outlet_id, "min": s.RIDER_PAYOUT_MIN_PAISE, "hold": s.RIDER_PAYOUT_ACCOUNT_HOLD_HOURS,
                 "n": PAYOUT_BATCH_MAX_LINES},
            )
        ).all()  # fmt: skip
        candidates = [
            Candidate(
                rider_id=r.id,
                admin_user_id=r.admin_user_id,
                balance_paise=int(r.balance),
                account=None
                if r.ifsc is None
                else {
                    "ifsc": r.ifsc,
                    "last4": r.last4,
                    "holder_name": r.holder_name,
                    "changed_at": r.changed_at,
                    "beneficiary_ref": r.beneficiary_ref,
                },
                account_settled=bool(r.settled),
                account_failed=bool(r.failed),
            )
            for r in rows
        ]
        plan = plan_payout(candidates, s.RIDER_PAYOUT_MIN_PAISE)
        if not plan.lines:
            raise PayoutNothingToPayError(data={"skipped": _native({"s": plan.skipped})["s"]})
        line_rows = []
        ledger_rows = []
        for c in plan.lines:
            assert c.account is not None  # noqa: S101 - plan_payout lists only riders with an account
            line_id = uuid7()
            line_rows.append(
                {
                    "id": line_id,
                    "batch_id": batch.id,
                    "rider_id": c.rider_id,
                    "rider_admin_user_id": c.admin_user_id,
                    "amount_paise": c.balance_paise,
                    "status": L.HELD.value,
                    "ifsc": c.account["ifsc"],
                    "last4": c.account["last4"],
                    "holder_name": c.account["holder_name"],
                    "account_changed_at": c.account["changed_at"],
                    "beneficiary_ref": c.account["beneficiary_ref"],
                }
            )
            ledger_rows.append(
                {
                    "id": uuid7(),
                    "rider_id": c.rider_id,
                    "outlet_id": outlet_id,
                    "kind": EarningKind.PAYOUT.value,
                    "amount_paise": -c.balance_paise,
                    "payout_line_id": line_id,
                    "actor_id": self.actor.subject_id,
                }
            )
        await session.execute(insert(RiderPayoutLine), line_rows)
        # ORDER MATTERS: the ledger rows FIRST (the trigger stamps the period they close), then the riders' new period
        await session.execute(insert(LEDGER), ledger_rows)
        await session.execute(CLOSE_PERIOD, {"b": batch.id})
        batch.total_paise = plan.total_paise
        batch.line_count = len(plan.lines)
        await session.flush()
        await session.refresh(batch)  # the DB clock's expires_at, the new version
        self.uow.add_event(payout_batch_event(batch, RIDER_PAYOUT_DRAFTED, skipped=len(plan.skipped)))
        shown = ("id", "rider_id", "amount_paise", "status", "ifsc", "last4")
        lines = [{f: row[f] for f in shown} for row in line_rows]
        data = {**batch_data(batch), "lines": _native({"l": lines})["l"], "skipped": _native({"s": plan.skipped})["s"]}
        await self._remember(outlet_id, key, digest, 201, data)
        RIDER_PAYOUTS.labels(event="drafted").inc()
        RIDER_PAYOUT_PAISE.labels(event="drafted").inc(plan.total_paise)
        log.info(
            "delivery.payout_drafted",
            outlet_id=str(outlet_id),
            batch_id=str(batch.id),
            lines=len(plan.lines),
            skipped=len(plan.skipped),
            total_paise=plan.total_paise,
        )
        return batch

    # ------------------------------------------------------------------ decisions
    async def _lock(self, outlet_id: uuid.UUID, batch_id: uuid.UUID) -> RiderPayoutBatch:
        """LOCK 1: the batch row (+ whether it is past expires_at, on the DB clock)."""
        found = (
            await self.uow.session.execute(
                select(RiderPayoutBatch, (RiderPayoutBatch.expires_at <= func.now()).label("expired"))
                .where(RiderPayoutBatch.id == batch_id)
                .with_for_update(of=RiderPayoutBatch)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        row: RiderPayoutBatch | None = found[0] if found is not None else None
        if found is None or row is None or row.outlet_id != outlet_id:
            raise NotFoundError("Payout batch not found")
        self._row, self._expired = row, bool(found[1])
        return row

    def _draft_at(self, version: int, *, approving: bool) -> RiderPayoutBatch:
        """The locked batch is a DRAFT at the version the caller saw (approving: and not past expires_at)."""
        row = self._row
        assert row is not None  # noqa: S101 - _lock ran first
        if row.status == B.EXPIRED or (approving and row.status == B.DRAFT and self._expired):
            raise PayoutExpiredError()
        if row.status != B.DRAFT:
            raise PayoutNotDraftError(f"This payout batch is {row.status}.")
        if row.version != version:
            raise PayoutStaleError("The payout batch changed meanwhile. Reload it and retry.")
        return row

    async def decide(
        self, *, outlet_id: uuid.UUID, batch_id: uuid.UUID, version: int, key: str, approve: bool, note: str = ""
    ) -> tuple[dict[str, Any], bool]:
        """Approve / cancel, or the first answer for this Idempotency-Key. Returns (data, replayed)."""
        _check_key(key)
        verb = "approve" if approve else "cancel"
        body: dict[str, Any] = {"op": f"payout.{verb}", "batch_id": str(batch_id), "version": version}
        if not approve:
            body["note"] = note
        digest = request_hash(SCOPE, body)
        await self._lock(outlet_id, batch_id)  # LOCK 1: same-key taps serialise here
        replay = await self._replay(batch_id, key, digest)
        if replay is not None:
            return replay, True
        if approve:
            await self._approve(outlet_id=outlet_id, batch_id=batch_id, version=version, key=key, digest=digest)
        else:
            await self._cancel(
                outlet_id=outlet_id, batch_id=batch_id, version=version, key=key, digest=digest, note=note
            )
        return self._data, False

    @audit_log("rider_pay.payout.approve", entity="rider_payout_batch", entity_arg="batch_id", snapshot="_snap_batch")
    async def _approve(
        self, *, outlet_id: uuid.UUID, batch_id: uuid.UUID, version: int, key: str, digest: str
    ) -> RiderPayoutBatch:
        session = self.uow.session
        batch = self._draft_at(version, approving=True)
        if batch.created_by == self.actor.subject_id:
            raise PayoutSelfApprovalError()  # four eyes (CHECK four_eyes refuses it too)
        if await session.scalar(PAID_BY_BATCH, {"b": batch.id, "u": self.actor.subject_id}):
            raise RiderReviewSelfError("This batch pays you: another person must approve it.")
        large = self.settings.RIDER_PAYOUT_LARGE_BATCH_PAISE
        if batch.total_paise > large and not self.can(Permission.RIDER_PAY_PAYOUT_APPROVE_LARGE, outlet_id):
            raise PayoutLargeError(data={"large_paise": large})
        await session.execute(
            update(RiderPayoutLine)
            .where(RiderPayoutLine.batch_id == batch.id)
            .values(status=L.APPROVED.value, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        batch.close(B.APPROVED, self.actor.subject_id)
        await session.flush()
        await session.refresh(batch)
        self.uow.add_event(payout_batch_event(batch, RIDER_PAYOUT_APPROVED))
        await self._remember(batch.id, key, digest, 200, batch_data(batch))
        RIDER_PAYOUTS.labels(event="approved").inc()
        RIDER_PAYOUT_PAISE.labels(event="approved").inc(batch.total_paise)
        log.info("delivery.payout_approved", batch_id=str(batch.id), total_paise=batch.total_paise)
        return batch

    @audit_log("rider_pay.payout.cancel", entity="rider_payout_batch", entity_arg="batch_id", snapshot="_snap_batch")
    async def _cancel(
        self, *, outlet_id: uuid.UUID, batch_id: uuid.UUID, version: int, key: str, digest: str, note: str
    ) -> RiderPayoutBatch:
        session = self.uow.session
        batch = self._draft_at(version, approving=False)
        given_back = await _give_back(session, batch, self.actor.subject_id)  # LOCK 2: the riders
        batch.close(B.CANCELLED, self.actor.subject_id, note)
        await session.flush()
        await session.refresh(batch)
        self.uow.add_event(payout_batch_event(batch, RIDER_PAYOUT_CANCELLED, given_back_paise=given_back))
        await self._remember(batch.id, key, digest, 200, batch_data(batch))
        RIDER_PAYOUTS.labels(event="cancelled").inc()
        RIDER_PAYOUT_PAISE.labels(event="cancelled").inc(given_back)
        log.info("delivery.payout_cancelled", batch_id=str(batch.id), given_back_paise=given_back)
        return batch

    # ------------------------------------------------------------------ reads
    async def batches(self, outlet_id: uuid.UUID, status: PayoutBatchStatus | None, limit: int) -> list[Any]:
        """Newest first. PERF: ix_rider_payout_batches_outlet (one statement)."""
        stmt = select(RiderPayoutBatch).where(RiderPayoutBatch.outlet_id == outlet_id)
        if status is not None:
            stmt = stmt.where(RiderPayoutBatch.status == status.value)
        stmt = stmt.order_by(RiderPayoutBatch.created_at.desc()).limit(min(limit, PAYOUT_LIST_MAX))
        return list((await self.uow.session.scalars(stmt)).all())

    async def batch(self, outlet_id: uuid.UUID, batch_id: uuid.UUID) -> tuple[RiderPayoutBatch, list[Any]]:
        """One batch and its lines (with the rider's name). 2 statements. PERF: uq_rider_payout_lines_batch_rider."""
        b = await self.uow.session.get(RiderPayoutBatch, batch_id)
        if b is None or b.outlet_id != outlet_id:
            raise NotFoundError("Payout batch not found")
        return b, list((await self.uow.session.execute(LINES_OF, {"b": b.id})).all())


async def my_payouts(session: AsyncSession, settings: Settings, rider: Rider, limit: int) -> dict[str, Any]:
    """
    A rider's own payouts, newest first, and the account they go to (IFSC + last 4 digits: a rider who does not
    recognise it can raise it before a draft pays it). 2 statements after the rider row.
    PERF: ix_rider_payout_lines_rider.
    """
    account = await session.get(RiderPayoutAccount, rider.id)
    rows = (await session.execute(MY_LINES, {"r": rider.id, "n": min(limit, PAYOUT_LIST_MAX)})).all()
    hold = timedelta(hours=settings.RIDER_PAYOUT_ACCOUNT_HOLD_HOURS)
    return {
        "earnings_balance_paise": rider.earnings_balance_paise,
        "account": None
        if account is None
        else {
            "ifsc": account.ifsc,
            "last4": account.last4,
            "changed_at": account.changed_at,
            "payable_from": account.changed_at + hold,
            "registered": account.beneficiary_ref is not None,
            "failed": account.failed_at is not None,
        },
        "payouts": [dict(r._mapping) for r in rows],
    }


# ---------------------------------------------------------------------------------------------- expiry (job)
DUE = text("""
SELECT id FROM rider_payout_batches WHERE status = 'DRAFT' AND expires_at <= now() ORDER BY expires_at LIMIT :n
""")


async def expire_payouts(
    factory: async_sessionmaker[AsyncSession], limit: int = PAYOUT_EXPIRE_MAX_BATCHES
) -> tuple[int, int]:
    """
    Drafts past expires_at -> EXPIRED, each in its OWN transaction: the batch row (SKIP LOCKED: one being approved or
    cancelled right now is left to that decision, which refuses it as expired, or to the next run), then the riders,
    every line's money back (no actor). Returns (batches expired, paise given back).
    PERF: ix_rider_payout_batches_expiry.
    """
    async with factory() as session:
        due = [r.id for r in (await session.execute(DUE, {"n": limit})).all()]
    expired = paise = 0
    for batch_id in due:
        async with UnitOfWork(factory) as uow:
            batch = await uow.session.scalar(
                select(RiderPayoutBatch)
                .where(
                    RiderPayoutBatch.id == batch_id,
                    RiderPayoutBatch.status == B.DRAFT.value,
                    RiderPayoutBatch.expires_at <= func.now(),
                )
                .with_for_update(skip_locked=True)
            )
            if batch is None:
                continue
            given_back = await _give_back(uow.session, batch, None)
            batch.close(B.EXPIRED, None)
            await uow.session.flush()
            await uow.session.refresh(batch)
            uow.add_event(payout_batch_event(batch, RIDER_PAYOUT_CANCELLED, given_back_paise=given_back))
            await uow.commit()
        expired += 1
        paise += given_back
        RIDER_PAYOUTS.labels(event="expired").inc()
        RIDER_PAYOUT_PAISE.labels(event="expired").inc(given_back)
    if expired:
        log.warning("delivery.payouts_expired", count=expired, given_back_paise=paise)
    return expired, paise
