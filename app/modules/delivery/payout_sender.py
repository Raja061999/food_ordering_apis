"""
PURPOSE:    Sending approved rider payout lines to the bank and applying its answers (Phase 9c-2b-2, ADR 0046):
              - send_batch: one approved batch's lines (the `rider-payouts` consumer, on RiderPayoutApproved);
              - run_payout_sends: the job (delivery.payouts_send): lines no consumer sent (the consumer was down, the
                breaker was open, a budget ran out), lines SENDING without an answer for RIDER_PAYOUT_SEND_STUCK_MINUTES
                (a timeout, a crash between the bank's answer and our commit, a PENDING transfer), lines that cannot
                be sent (no bank reference); then the gauge rider_payout_lines_stuck;
              - settle_line: one answer applied (PAID / FAILED / still PENDING), in its own transaction.
LAYER:      modules / delivery (application)
DEPENDS ON: delivery (models, bank, events), core.uow, core.metrics
USED BY:    delivery.payout_consumer, scheduler.registry (delivery.payouts_send), tests

THE THREE STEPS (the refunds pattern, payments.refunds): CLAIM (APPROVED -> SENDING, sent_at, attempts + 1; SKIP
LOCKED: two senders never take the same line; committed) -> CALL the bank with NO transaction open -> SETTLE (its own
transaction). A crash anywhere leaves either an APPROVED line (never sent) or a SENDING one (outcome unknown), and
both are picked up again.

RULES:
  - the transfer key at the bank is the LINE'S ID, on every attempt: a retry can never pay twice (the bank answers
    the same key with the same transfer);
  - APPROVED means "the bank never received it": a line goes back from SENDING to APPROVED ONLY when the call was
    never made (the breaker was open, the budget ran out before the call). Once a call was made, ONLY THE BANK'S
    ANSWER moves the line: a timeout leaves it SENDING, and the job ASKS (transfer_status) before it sends the same
    key again;
  - FAILED (the bank refused): one PAYOUT_REVERSAL gives the money back to the rider's balance (current period), and
    the account is flagged (failed_at) if it is still the one the line was sent to: the next draft skips it
    (ACCOUNT_FAILED) until a manager enters it again. Never retried automatically: that would hit the same account;
  - a batch is COMPLETED when no line is APPROVED / SENDING (counted under the batch row lock, so the last answer
    completes it exactly once): event RiderPayoutCompleted.
LOCK ORDER (settle): payout batch -> payout line -> rider -> payout account. Claim: payout lines only (SKIP LOCKED).
PII: logs, metrics and events carry ids, amounts and the bank's codes; never an account detail or a name.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, cast

from sqlalchemy import Table, Uuid, bindparam, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.rider_pay import (
    PAYOUT_SEND_MAX_LINES,
    RIDER_PAYOUT_COMPLETED,
    EarningKind,
    PayoutLineStatus,
)
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import RIDER_PAYOUT_LINES, RIDER_PAYOUT_LINES_STUCK, RIDER_PAYOUT_PAISE
from app.core.uow import UnitOfWork
from app.modules.delivery.bank import (
    BankCircuitOpenError,
    BankRejectedError,
    BankUnavailableError,
    PayoutBank,
    TransferHandle,
    TransferState,
)
from app.modules.delivery.events import payout_batch_event
from app.modules.delivery.models import RiderEarningEntry, RiderPayoutBatch, RiderPayoutLine

log = get_logger()
L = PayoutLineStatus
LEDGER = cast(Table, RiderEarningEntry.__table__)
CHUNK = 20  # lines claimed at a time (a budget or an open breaker releases at most this many unsent)
NOT_REGISTERED = "NOT_REGISTERED"  # a line drafted before the bank step: nothing to pay it with
Faults = Callable[[str], Awaitable[None]]

_RETURNING = "RETURNING l.id, l.batch_id, l.beneficiary_ref, l.amount_paise, l.attempts"
CLAIM_BATCH = text(f"""
UPDATE rider_payout_lines l SET status = 'SENDING', sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE batch_id = :b AND status = 'APPROVED' AND beneficiary_ref IS NOT NULL
               ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED)
{_RETURNING}
""").bindparams(bindparam("b", type_=Uuid()))  # noqa: S608 - a constant
CLAIM_ANY = text(f"""
UPDATE rider_payout_lines l SET status = 'SENDING', sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE status = 'APPROVED' AND beneficiary_ref IS NOT NULL
               ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED)
{_RETURNING}
""")  # noqa: S608 - a constant; PERF: ix_rider_payout_lines_open
CLAIM_STUCK = text(f"""
UPDATE rider_payout_lines l SET sent_at = now(), attempts = l.attempts + 1, updated_at = now()
WHERE l.id IN (SELECT id FROM rider_payout_lines
               WHERE status = 'SENDING' AND sent_at < now() - make_interval(mins => :m)
               ORDER BY sent_at LIMIT :n FOR UPDATE SKIP LOCKED)
{_RETURNING}
""")  # noqa: S608 - a constant; PERF: ix_rider_payout_lines_open
RELEASE = text("""
UPDATE rider_payout_lines SET status = 'APPROVED', updated_at = now()
WHERE id = :id AND status = 'SENDING' AND attempts = :attempts
""").bindparams(bindparam("id", type_=Uuid()))
UNREGISTERED = text("""
SELECT id FROM rider_payout_lines WHERE status = 'APPROVED' AND beneficiary_ref IS NULL ORDER BY id LIMIT :n
""")
STUCK = text("""
SELECT count(*) FROM rider_payout_lines l JOIN rider_payout_batches b ON b.id = l.batch_id
WHERE l.status IN ('APPROVED', 'SENDING') AND b.decided_at < now() - make_interval(mins => :m)
""")  # PERF: ix_rider_payout_lines_open
OPEN_LINES = text(
    "SELECT count(*) FROM rider_payout_lines WHERE batch_id = :b AND status IN ('APPROVED', 'SENDING')"
).bindparams(bindparam("b", type_=Uuid()))
LOCK_RIDER = text("SELECT id FROM riders WHERE id = :r FOR UPDATE").bindparams(bindparam("r", type_=Uuid()))
GIVE_BACK = text("""
UPDATE riders SET earnings_balance_paise = earnings_balance_paise + :amt, version = version + 1, updated_at = now()
WHERE id = :r
""").bindparams(bindparam("r", type_=Uuid()))
FLAG_ACCOUNT = text("""
UPDATE rider_payout_accounts SET failed_at = now(), failure_code = :code, version = version + 1, updated_at = now()
WHERE rider_id = :r AND beneficiary_ref = :ref AND failed_at IS NULL
""").bindparams(bindparam("r", type_=Uuid()))


@dataclass(slots=True)
class SendRun:
    """What one sender run did (the job's result; the consumer logs it)."""

    sent: int = 0  # bank calls made
    paid: int = 0
    failed: int = 0
    pending: int = 0  # the bank accepted, not settled yet: asked again later
    unknown: int = 0  # no answer (timeout / lost): left SENDING, asked again later
    released: int = 0  # claimed but never sent (breaker open / budget): back to APPROVED
    already: int = 0  # someone else settled it first
    stopped: str | None = None  # "breaker_open" | "budget"


@dataclass(frozen=True, slots=True)
class Claimed:
    id: uuid.UUID
    batch_id: uuid.UUID
    beneficiary_ref: str
    amount_paise: int
    attempts: int


async def _claim(factory: async_sessionmaker[AsyncSession], sql: Any, params: dict[str, Any]) -> list[Claimed]:
    async with UnitOfWork(factory) as uow:
        rows = (await uow.session.execute(sql, params)).all()
        await uow.commit()
    return [Claimed(r.id, r.batch_id, r.beneficiary_ref, int(r.amount_paise), int(r.attempts)) for r in rows]


async def _release(factory: async_sessionmaker[AsyncSession], claims: list[Claimed], run: SendRun) -> None:
    """Claimed lines whose call was NEVER made back to APPROVED (the attempt number guards against a later claim)."""
    if not claims:
        return
    async with UnitOfWork(factory) as uow:
        for c in claims:
            await uow.session.execute(RELEASE, {"id": c.id, "attempts": c.attempts})
        await uow.commit()
    run.released += len(claims)
    RIDER_PAYOUT_LINES.labels(outcome="released").inc(len(claims))


# ---------------------------------------------------------------------------------------------- settle
async def settle_line(
    factory: async_sessionmaker[AsyncSession],
    line_id: uuid.UUID,
    handle: TransferHandle,
    *,
    from_status: PayoutLineStatus = L.SENDING,
) -> str:
    """
    Apply the bank's answer for one line (own transaction). Returns paid | failed | pending | already | mismatch.
    Idempotent: a line no longer in `from_status` is not touched ("already"). `from_status=APPROVED` only for a line
    that can never be sent (no bank reference: failed without a call).
    """
    async with UnitOfWork(factory) as uow:
        outcome = await _settle_in(uow, line_id, handle, from_status)
        await uow.commit()
    RIDER_PAYOUT_LINES.labels(outcome=outcome).inc()
    return outcome


async def _settle_in(uow: UnitOfWork, line_id: uuid.UUID, handle: TransferHandle, from_status: PayoutLineStatus) -> str:
    session = uow.session
    batch_id = await session.scalar(select(RiderPayoutLine.batch_id).where(RiderPayoutLine.id == line_id))
    if batch_id is None:
        return "already"
    batch = await session.scalar(  # LOCK 1: the batch (every answer of a batch takes turns: one completes it)
        select(RiderPayoutBatch)
        .where(RiderPayoutBatch.id == batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    line = await session.scalar(  # LOCK 2: the line
        select(RiderPayoutLine)
        .where(RiderPayoutLine.id == line_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert batch is not None and line is not None  # noqa: S101 - FK
    if line.status != from_status:
        return "already"
    mine = (RiderPayoutLine.id == line.id) & (RiderPayoutLine.status == from_status.value)
    if handle.state is TransferState.PENDING:
        await session.execute(update(RiderPayoutLine).where(mine).values(bank_ref=handle.ref, updated_at=func.now()))
        return "pending"
    if handle.state is TransferState.PROCESSED and handle.amount_paise != line.amount_paise:
        # the bank says it paid ANOTHER amount for this key: never "settle" that; left SENDING, loudly
        log.error("delivery.payout_amount_mismatch", line_id=str(line.id), bank_paise=handle.amount_paise,
                  line_paise=line.amount_paise)  # fmt: skip
        return "mismatch"
    if handle.state is TransferState.PROCESSED:
        await session.execute(
            update(RiderPayoutLine)
            .where(mine)
            .values(status=L.PAID.value, bank_ref=handle.ref, settled_at=func.now(), updated_at=func.now())
        )
        batch.paid_count += 1
        batch.paid_paise += line.amount_paise
        RIDER_PAYOUT_PAISE.labels(event="paid").inc(line.amount_paise)
        outcome = "paid"
    else:
        code = (handle.failure_code or "FAILED")[:40]
        await session.execute(LOCK_RIDER, {"r": line.rider_id})  # LOCK 3: the rider
        await session.execute(
            insert(LEDGER).values(
                id=uuid7(),
                rider_id=line.rider_id,
                outlet_id=batch.outlet_id,
                kind=EarningKind.PAYOUT_REVERSAL.value,
                amount_paise=line.amount_paise,
                payout_line_id=line.id,
                actor_id=None,  # the bank's refusal: nobody decided it
            )
        )
        await session.execute(GIVE_BACK, {"r": line.rider_id, "amt": line.amount_paise})
        if line.beneficiary_ref is not None:  # LOCK 4: the account, only if it is still the one this line went to
            await session.execute(FLAG_ACCOUNT, {"r": line.rider_id, "ref": line.beneficiary_ref, "code": code})
        await session.execute(
            update(RiderPayoutLine)
            .where(mine)
            .values(
                status=L.FAILED.value,
                failure_code=code,
                bank_ref=handle.ref or line.bank_ref,
                settled_at=func.now(),
                updated_at=func.now(),
            )
        )
        batch.failed_count += 1
        batch.failed_paise += line.amount_paise
        RIDER_PAYOUT_PAISE.labels(event="failed").inc(line.amount_paise)
        log.warning("delivery.payout_line_failed", line_id=str(line.id), batch_id=str(batch.id), bank_code=code,
                    amount_paise=line.amount_paise)  # fmt: skip
        outcome = "failed"
    await session.flush()
    if not await session.scalar(OPEN_LINES, {"b": batch.id}):
        batch.complete()
        await session.flush()
        await session.refresh(batch)
        uow.add_event(
            payout_batch_event(
                batch,
                RIDER_PAYOUT_COMPLETED,
                paid_count=batch.paid_count,
                paid_paise=batch.paid_paise,
                failed_count=batch.failed_count,
                failed_paise=batch.failed_paise,
            )
        )
        log.info("delivery.payout_completed", batch_id=str(batch.id), paid=batch.paid_count, failed=batch.failed_count)
    return outcome


# ---------------------------------------------------------------------------------------------- send
async def _send(
    factory: async_sessionmaker[AsyncSession],
    bank: PayoutBank,
    run: SendRun,
    claims: list[Claimed],
    deadline: float,
    *,
    ask_first: bool,
    faults: Faults | None,
) -> bool:
    """Call the bank for each claimed line (no transaction open), settle each answer. False = stop the run."""
    for i, c in enumerate(claims):
        if time.monotonic() >= deadline:
            run.stopped = "budget"
            if not ask_first:
                await _release(factory, claims[i:], run)  # never called: nothing sent
            return False
        key = str(c.id)  # RULE: the line's id, on every attempt
        transferring = not ask_first
        try:
            handle = await bank.transfer_status(key) if ask_first else None
            if handle is None:  # never received (or a fresh line): send it, with the same key
                transferring = True
                handle = await bank.transfer(key, c.beneficiary_ref, c.amount_paise)
                run.sent += 1
        except BankCircuitOpenError:
            run.stopped = "breaker_open"
            if not ask_first:
                await _release(factory, claims[i:], run)  # this call and the rest were never made
            return False  # a stuck line stays SENDING: asked again next time
        except BankUnavailableError:
            run.sent += int(transferring)  # the transfer may have reached the bank
            run.unknown += 1  # an answer may be lost: left SENDING, asked again later
            RIDER_PAYOUT_LINES.labels(outcome="unknown").inc()
            continue
        except BankRejectedError as exc:
            run.sent += int(transferring)
            handle = TransferHandle("", TransferState.FAILED, c.amount_paise, exc.code)
        if faults is not None:
            await faults("after_bank")  # a test hook: a crash between the bank's answer and our commit
        outcome = await settle_line(factory, c.id, handle)
        if outcome == "mismatch":
            run.unknown += 1
        else:
            setattr(run, outcome, getattr(run, outcome) + 1)
    return True


async def send_batch(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    bank: PayoutBank,
    batch_id: uuid.UUID,
    *,
    faults: Faults | None = None,
) -> SendRun:
    """One approved batch's APPROVED lines, CHUNK at a time, within RIDER_PAYOUT_SEND_BUDGET_S (the consumer)."""
    run = SendRun()
    deadline = time.monotonic() + settings.RIDER_PAYOUT_SEND_BUDGET_S
    while True:
        claims = await _claim(factory, CLAIM_BATCH, {"b": batch_id, "n": CHUNK})
        if not claims or not await _send(factory, bank, run, claims, deadline, ask_first=False, faults=faults):
            break
    log.info("delivery.payout_batch_sent", batch_id=str(batch_id), **asdict(run))
    return run


async def run_payout_sends(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    bank: PayoutBank,
    *,
    faults: Faults | None = None,
) -> SendRun:
    """The job: unsendable lines failed, stuck lines asked about, unsent lines sent; then the stuck gauge."""
    run = SendRun()
    deadline = time.monotonic() + settings.RIDER_PAYOUT_SEND_BUDGET_S
    async with factory() as session:
        unregistered = [r.id for r in (await session.execute(UNREGISTERED, {"n": PAYOUT_SEND_MAX_LINES})).all()]
    for line_id in unregistered:  # drafted before the bank step: no call can pay it (its money goes back)
        refused = TransferHandle("", TransferState.FAILED, 0, NOT_REGISTERED)
        outcome = await settle_line(factory, line_id, refused, from_status=L.APPROVED)
        setattr(run, outcome, getattr(run, outcome) + 1)
    budget = PAYOUT_SEND_MAX_LINES
    for sql, ask_first in ((CLAIM_STUCK, True), (CLAIM_ANY, False)):
        while budget > 0 and run.stopped is None:
            params: dict[str, Any] = {"n": min(CHUNK, budget)}
            if ask_first:
                params["m"] = settings.RIDER_PAYOUT_SEND_STUCK_MINUTES
            claims = await _claim(factory, sql, params)
            budget -= len(claims)
            if not claims or not await _send(factory, bank, run, claims, deadline, ask_first=ask_first, faults=faults):
                break
    async with factory() as session:
        stuck = int(await session.scalar(STUCK, {"m": settings.RIDER_PAYOUT_STUCK_ALERT_MINUTES}) or 0)
    RIDER_PAYOUT_LINES_STUCK.set(stuck)
    if stuck:
        log.warning("delivery.payout_lines_stuck", count=stuck)
    return run
