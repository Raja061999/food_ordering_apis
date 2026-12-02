"""
PURPOSE:    Rider settlement at an outlet (Phase 9c-2a, ADR 0044): the review of deposit variances (a shortfall is
            DEDUCTed from earnings, capped, or WAIVEd; an overage is CONFIRMed), maker-checker adjustments of a
            rider's cash in hand (after the deposit's POS shift closed) or earnings, and their queues.
LAYER:      modules / delivery (application + domain)
DEPENDS ON: delivery (models, errors, events, riders, cash._move_cash, earnings.deductible), audit
USED BY:    delivery.router_pay

RESOLVING A VARIANCE (rider_cash:review):
  - four eyes: the reviewer is neither the cashier who counted the variance nor its rider (403 RIDER_REVIEW_SELF;
    the DB trigger rider_cash_resolution_check refuses it too);
  - SHORT: DEDUCT or WAIVE `amount_paise` (0 < amount <= what is still open), with `expected_open_paise` = the open
    amount the reviewer was shown (409 RIDER_VARIANCE_CHANGED otherwise: a double tap cannot deduct twice). A
    RESOLUTION row (-amount on the shortfall) and, for DEDUCT, a DEDUCTION row (-amount on earnings). A DEDUCT takes
    min(requested, earnings.deductible()): the CAP's base is the PAY PERIOD (RIDER_DEDUCTION_MAX_PCT of what the rider
    earned since the last payout, minus what this period already deducted, never above the balance). The REMAINDER
    is not deducted and not waived: it stays open on the variance (the review queue) for a later decision when the
    rider has earned more, or a WAIVE. Only the amount actually deducted lowers shortfall_open_paise. A cap of 0 ->
    409 RIDER_DEDUCTION_CAP (nothing is written). Several partial decisions may close one variance;
  - OVER: CONFIRM (once). The extra cash stays in the drawer as recorded; nothing is credited to anyone;
  - never on a reversed variance; a variance with any decision can no longer be reversed (cash.reverse).
ADJUSTMENTS (rider_pay:adjust_request -> rider_pay:adjust_approve):
  - the requester is not the rider; the decider is neither the requester nor the rider (403, CHECKs in the DB);
  - CASH after the deposit's shift closed (a named entry whose shift is still OPEN -> 409: reverse it instead);
    the closed drawer and its Z-report are never touched. EARNINGS: any correction / bonus;
  - approval: one ledger row in the target's ledger; never below zero (409 RIDER_ADJUSTMENT_INSUFFICIENT); a CASH
    adjustment that brings cash in hand to 0 marks the HELD collections DEPOSITED (settled by the adjustment row);
  - `version` makes a stale screen 409; a decided request cannot be decided again (409 ADJUSTMENT_NOT_PENDING);
  - a request EXPIRES undecided after RIDER_ADJUSTMENT_EXPIRY_DAYS (expires_at, fixed at the request): approving or
    rejecting it then -> 409 RIDER_ADJUSTMENT_EXPIRED (the delivery.adjustments_expire job marks it EXPIRED);
  - |amount| > RIDER_ADJUSTMENT_LARGE_PAISE: approving also needs rider_pay:adjust_approve_large (403
    RIDER_ADJUSTMENT_LARGE): head office, not the outlet;
  - Idempotency-Key (required) on request / approve / reject: staff keys (scope rider_pay; subject = the rider for a
    request, the adjustment for a decision). The same key + body replays the first answer and writes nothing; the
    same key + another body -> 409 IDEMPOTENCY_KEY_REUSED. A NEW key on a decided adjustment -> 409 (never twice).
LOCK ORDER: resolve: rider (the trigger then locks the variance row; resolve never locks a POS shift). Adjustment
  approval: the adjustment row, then the rider. No path locks a rider and then an adjustment, or a variance and then
  a rider, so they cannot deadlock (docs/CONCURRENCY.md).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import orjson
from sqlalchemy import Uuid, bindparam, func, select, text, update

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope
from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.pos import ShiftStatus
from app.common.static_data.rider_cash import RiderCashKind, SettlementState
from app.common.static_data.rider_pay import (
    ADJUSTMENT_LIST_MAX,
    REVIEW_LIST_MAX,
    RIDER_ADJUSTMENT_APPROVED,
    RIDER_VARIANCE_RESOLVED,
    SHORT_DECISIONS,
    AdjustmentStatus,
    AdjustmentTarget,
    EarningKind,
    Resolution,
)
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.metrics import RIDER_ADJUSTMENTS, RIDER_VARIANCE_RESOLUTIONS, RIDER_VARIANCE_RESOLVED_PAISE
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
from app.modules.delivery.cash import _move_cash
from app.modules.delivery.earnings import deductible
from app.modules.delivery.errors import (
    AdjustmentExpiredError,
    AdjustmentInsufficientError,
    AdjustmentLargeError,
    AdjustmentNotPendingError,
    AdjustmentSelfApprovalError,
    AdjustmentUseReversalError,
    DeductionCapError,
    RiderReviewSelfError,
    StaleAdjustmentError,
    VarianceChangedError,
    VarianceNotOpenError,
)
from app.modules.delivery.events import rider_pay_event
from app.modules.delivery.models import Rider, RiderAdjustment, RiderCashEntry, RiderEarningEntry
from app.modules.delivery.riders import lock_riders
from app.modules.pos.models import PosShift
from app.modules.rbac.effective import EffectivePermissions

log = get_logger()
C = RiderCashKind
SCOPE = IdempotencyScope.RIDER_PAY
_KEY_RE = re.compile(rf"^[A-Za-z0-9_-]{{{KEY_MIN},{KEY_MAX}}}$")


def _check_key(key: str) -> None:
    if not _KEY_RE.match(key):
        raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")


def adjustment_data(a: RiderAdjustment) -> dict[str, Any]:
    """The response data of an adjustment (JSON-native: it is also the stored Idempotency-Key answer)."""
    fields = (
        "id", "rider_id", "outlet_id", "target", "amount_paise", "reason", "related_entry_id", "status",
        "requested_by", "decided_by", "decided_at", "expires_at", "version", "created_at",
    )  # fmt: skip
    data: dict[str, Any] = orjson.loads(orjson.dumps({f: getattr(a, f) for f in fields}, default=str))  # asyncpg's UUID
    return data


# What is still open on one variance: its shortfall + the (negative) resolutions so far; whether it was reversed /
# decided. One statement. PERF: ix_rider_cash_ledger_related (partial), uq_rider_cash_ledger_reverses (partial).
OPEN_OF = text("""
SELECT coalesce(sum(r.shortfall_paise) FILTER (WHERE r.kind = 'RESOLUTION'), 0) AS resolved,
       count(*) FILTER (WHERE r.kind = 'RESOLUTION') AS decisions,
       EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = :v) AS reversed
FROM rider_cash_ledger r WHERE r.related_id = :v
""").bindparams(bindparam("v", type_=Uuid()))


@dataclass(frozen=True, slots=True)
class ResolveRequest:
    decision: Resolution
    note: str
    amount_paise: int | None = None  # DEDUCT / WAIVE
    expected_open_paise: int | None = None  # DEDUCT / WAIVE: the open amount the reviewer saw


@dataclass(frozen=True, slots=True)
class AdjustmentRequest:
    target: AdjustmentTarget
    amount_paise: int
    reason: str
    related_entry_id: uuid.UUID | None = None


class RiderSettlementDesk:
    """An outlet's variance review and rider adjustments (see module docstring)."""

    def __init__(
        self, uow: UnitOfWork, container: AppContainer, actor: Principal, permissions: EffectivePermissions
    ) -> None:
        self.uow = uow
        self.settings = container.settings
        self.actor = actor
        self.permissions = permissions
        self._row: RiderAdjustment | None = None  # the adjustment locked by approve / reject
        self._expired = False
        self._data: dict[str, Any] = {}  # the answer built inside the audited (committing) step

    def can(self, permission: Permission, outlet_id: uuid.UUID) -> bool:
        return self.permissions.allows(permission, str(outlet_id))

    # ------------------------------------------------------------------ snapshots (audit)
    async def _open(self, variance: RiderCashEntry) -> tuple[int, int, bool]:
        row = (await self.uow.session.execute(OPEN_OF, {"v": variance.id})).one()
        return variance.shortfall_paise + int(row.resolved), int(row.decisions), bool(row.reversed)

    async def _snap_variance(self, variance_id: uuid.UUID) -> dict[str, Any] | None:
        v = await self.uow.session.get(RiderCashEntry, variance_id)
        if v is None or v.kind != C.VARIANCE:
            return None
        open_paise, decisions, _ = await self._open(v)
        return {"amount_paise": v.amount_paise, "open_paise": open_paise, "decisions": decisions}

    async def _snap_adjustment(self, adjustment_id: uuid.UUID) -> dict[str, Any] | None:
        a = await self.uow.session.get(RiderAdjustment, adjustment_id, populate_existing=True)
        if a is None:
            return None
        return {"status": a.status, "target": a.target, "amount_paise": a.amount_paise, "decided_by": a.decided_by}

    def _short_amount(self, rider: Rider, req: ResolveRequest, open_paise: int) -> tuple[int, int]:
        """(requested, decided) for a SHORT variance: checks the open amount the reviewer saw; a DEDUCT is capped."""
        if open_paise == 0:
            raise VarianceNotOpenError("This shortfall is already fully resolved.")
        if req.expected_open_paise != open_paise:
            raise VarianceChangedError(data={"open_paise": open_paise})
        requested = req.amount_paise or 0
        if not 0 < requested <= open_paise:
            raise InvalidInputError(f"amount_paise must be 1..{open_paise} (what is still open).")
        if req.decision is not Resolution.DEDUCT:
            return requested, requested
        cap = deductible(rider, self.settings)
        if cap == 0:  # nothing can be taken now: no zero-amount decision is recorded
            raise DeductionCapError(
                data={
                    "max_deductible_paise": 0,
                    "earnings_balance_paise": rider.earnings_balance_paise,
                    "max_pct": self.settings.RIDER_DEDUCTION_MAX_PCT,
                }
            )
        return requested, min(requested, cap)  # the rest stays open on the variance (carried forward)

    # ------------------------------------------------------------------ variance review
    @audit_log("rider_cash.resolve", entity="rider_cash_entry", entity_arg="variance_id", snapshot="_snap_variance")
    async def resolve(self, *, outlet_id: uuid.UUID, variance_id: uuid.UUID, req: ResolveRequest) -> dict[str, Any]:
        session = self.uow.session
        variance = await session.get(RiderCashEntry, variance_id)
        if variance is None or variance.outlet_id != outlet_id or variance.kind != C.VARIANCE:
            raise NotFoundError("Variance not found")
        rider = (await lock_riders(session, [variance.rider_id]))[variance.rider_id]  # LOCK: the rider
        if self.actor.subject_id in (variance.actor_id, rider.admin_user_id):
            raise RiderReviewSelfError()
        open_paise, decisions, reversed_ = await self._open(variance)
        if reversed_:
            raise VarianceNotOpenError("This variance was reversed.")
        short = variance.amount_paise < 0
        if short != (req.decision in SHORT_DECISIONS):
            raise InvalidInputError("A shortfall is DEDUCTed or WAIVEd; an overage is CONFIRMed.")
        amount = requested = 0
        if short:
            requested, amount = self._short_amount(rider, req, open_paise)
        elif decisions:
            raise VarianceNotOpenError("This overage was already confirmed.")
        resolution = RiderCashEntry(
            id=uuid7(),
            rider_id=rider.id,
            outlet_id=outlet_id,
            kind=C.RESOLUTION.value,
            amount_paise=0,
            shortfall_paise=-amount,
            related_id=variance.id,
            resolution=req.decision.value,
            note=req.note,
            actor_id=self.actor.subject_id,
        )
        session.add(resolution)
        rider.shortfall_open_paise -= amount
        if req.decision is Resolution.DEDUCT:
            session.add(
                RiderEarningEntry(
                    id=uuid7(),
                    rider_id=rider.id,
                    outlet_id=outlet_id,
                    kind=EarningKind.DEDUCTION.value,
                    amount_paise=-amount,
                    cash_entry_id=resolution.id,
                    actor_id=self.actor.subject_id,
                )
            )
            rider.earnings_balance_paise -= amount
            rider.deducted_period_paise += amount
        await session.flush()  # the cash row (its trigger re-checks everything above), the earnings row, the rider
        left = open_paise - amount
        self.uow.add_event(
            rider_pay_event(
                rider,
                RIDER_VARIANCE_RESOLVED,
                variance_id=str(variance.id),
                resolution_id=str(resolution.id),
                decision=req.decision.value,
                amount_paise=amount,
                requested_paise=requested,
                open_paise=left,
            )
        )
        RIDER_VARIANCE_RESOLUTIONS.labels(decision=req.decision.value).inc()
        if amount:
            RIDER_VARIANCE_RESOLVED_PAISE.labels(decision=req.decision.value).inc(amount)
        log.info("delivery.variance_resolved", rider_id=str(rider.id), decision=req.decision.value, amount_paise=amount)
        return {
            "variance_id": variance.id,
            "resolution_id": resolution.id,
            "decision": req.decision.value,
            "requested_paise": requested,
            "amount_paise": amount,
            "capped": amount < requested,
            "open_paise": left,
            "shortfall_open_paise": rider.shortfall_open_paise,
            "earnings_balance_paise": rider.earnings_balance_paise,
        }

    async def review_queue(self, outlet_id: uuid.UUID, limit: int) -> list[Any]:
        """Open variances (a shortfall not fully resolved, an overage not confirmed), oldest first. See REVIEW."""
        return list((await self.uow.session.execute(REVIEW, {"o": outlet_id, "n": min(limit, REVIEW_LIST_MAX)})).all())

    # ------------------------------------------------------------------ adjustments
    async def request(
        self, *, outlet_id: uuid.UUID, rider_id: uuid.UUID, key: str, req: AdjustmentRequest
    ) -> tuple[dict[str, Any], bool]:
        """A new request, or the first answer for this Idempotency-Key. Returns (data, replayed)."""
        _check_key(key)
        digest = request_hash(
            SCOPE,
            {
                "op": "adjustment.request",
                "rider_id": str(rider_id),
                "target": req.target.value,
                "amount_paise": req.amount_paise,
                "reason": req.reason,
                "related_entry_id": str(req.related_entry_id) if req.related_entry_id else None,
            },
        )
        claim = await IdempotencyStore(self.uow.session).staff_lookup(
            self.actor.subject_id, SCOPE, rider_id, key, digest
        )
        if claim.row is not None:  # a replay: nothing written, no audit row
            await self.uow.rollback()
            assert claim.row.response_body is not None  # noqa: S101 - born COMPLETED
            return dict(claim.row.response_body), True
        await self._request(outlet_id=outlet_id, rider_id=rider_id, key=key, digest=digest, req=req)
        return self._data, False

    async def _remember(self, subject_id: uuid.UUID, key: str, digest: str, status: int, data: dict[str, Any]) -> None:
        """The answer, stored with the change it names (same transaction). A same-key twin that won meanwhile ->
        409 IDEMPOTENCY_IN_PROGRESS (retry: the replay answers)."""
        self._data = data
        ttl = timedelta(hours=self.settings.IDEMPOTENCY_KEY_TTL_HOURS)
        if not await IdempotencyStore(self.uow.session).staff_insert_completed(
            self.actor.subject_id, SCOPE, subject_id, key, digest, status, data, ttl
        ):
            raise IdempotencyInProgressError()

    @audit_log("rider_pay.adjustment.request", entity="rider_adjustment", entity_arg=None, snapshot="_snap_adjustment")
    async def _request(
        self, *, outlet_id: uuid.UUID, rider_id: uuid.UUID, key: str, digest: str, req: AdjustmentRequest
    ) -> RiderAdjustment:
        session = self.uow.session
        cap = self.settings.RIDER_ADJUSTMENT_MAX_PAISE
        if req.amount_paise == 0 or abs(req.amount_paise) > cap:
            raise InvalidInputError(f"An adjustment is a non-zero amount of at most {cap} paise.")
        rider = await session.get(Rider, rider_id)
        if rider is None or rider.home_outlet_id != outlet_id:
            raise NotFoundError("Rider not found")
        if rider.admin_user_id == self.actor.subject_id:
            raise RiderReviewSelfError("You cannot request an adjustment of your own pay or cash.")
        if req.related_entry_id is not None:
            entry = await session.get(RiderCashEntry, req.related_entry_id)
            if entry is None or entry.rider_id != rider.id:
                raise NotFoundError("Cash entry not found")
            if req.target is AdjustmentTarget.CASH and entry.pos_shift_id is not None:
                status = await session.scalar(select(PosShift.status).where(PosShift.id == entry.pos_shift_id))
                if status == ShiftStatus.OPEN:  # a shift only ever goes OPEN -> CLOSED: true at approval too
                    raise AdjustmentUseReversalError()
        row = RiderAdjustment(
            id=uuid7(),
            rider_id=rider.id,
            outlet_id=outlet_id,
            rider_admin_user_id=rider.admin_user_id,
            target=req.target.value,
            amount_paise=req.amount_paise,
            reason=req.reason,
            related_entry_id=req.related_entry_id,
            status=AdjustmentStatus.REQUESTED.value,
            requested_by=self.actor.subject_id,
            expires_at=func.now() + timedelta(days=self.settings.RIDER_ADJUSTMENT_EXPIRY_DAYS),
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)  # the DB clock's created_at / expires_at
        await self._remember(rider.id, key, digest, 201, adjustment_data(row))
        return row

    # ------------------------------------------------------------------ decisions
    async def _lock(self, outlet_id: uuid.UUID, adjustment_id: uuid.UUID) -> RiderAdjustment:
        """LOCK 1: the adjustment row (+ whether it is past expires_at, on the DB clock)."""
        found = (
            await self.uow.session.execute(
                select(RiderAdjustment, (RiderAdjustment.expires_at <= func.now()).label("expired"))
                .where(RiderAdjustment.id == adjustment_id)
                .with_for_update(of=RiderAdjustment)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        row: RiderAdjustment | None = found[0] if found is not None else None
        if found is None or row is None or row.outlet_id != outlet_id:
            raise NotFoundError("Adjustment not found")
        self._row, self._expired = row, bool(found[1])
        return row

    def _checked(self, version: int) -> RiderAdjustment:
        """The locked row may be decided by this actor now (pending, not expired, current version, four eyes)."""
        row = self._row
        assert row is not None  # noqa: S101 - _lock ran first
        if row.status == AdjustmentStatus.EXPIRED or (row.status == AdjustmentStatus.REQUESTED and self._expired):
            raise AdjustmentExpiredError()
        if row.status != AdjustmentStatus.REQUESTED:
            raise AdjustmentNotPendingError(f"This adjustment is {row.status}.")
        if row.version != version:
            raise StaleAdjustmentError("The adjustment changed meanwhile. Reload it and retry.")
        if row.requested_by == self.actor.subject_id:
            raise AdjustmentSelfApprovalError()  # four eyes (CHECK four_eyes refuses it too)
        if row.rider_admin_user_id == self.actor.subject_id:
            raise RiderReviewSelfError("You cannot decide an adjustment of your own pay or cash.")
        return row

    async def decide(
        self, *, outlet_id: uuid.UUID, adjustment_id: uuid.UUID, version: int, key: str, approve: bool
    ) -> tuple[dict[str, Any], bool]:
        """Approve / reject, or the first answer for this Idempotency-Key. Returns (data, replayed)."""
        _check_key(key)
        verb = "approve" if approve else "reject"
        digest = request_hash(
            SCOPE, {"op": f"adjustment.{verb}", "adjustment_id": str(adjustment_id), "version": version}
        )
        await self._lock(outlet_id, adjustment_id)  # LOCK 1: same-key taps serialise here
        claim = await IdempotencyStore(self.uow.session).staff_lookup(
            self.actor.subject_id, SCOPE, adjustment_id, key, digest
        )
        if claim.row is not None:  # a replay: the first answer, nothing written
            await self.uow.rollback()
            assert claim.row.response_body is not None  # noqa: S101 - born COMPLETED
            return dict(claim.row.response_body), True
        if approve:
            await self._approve(
                outlet_id=outlet_id, adjustment_id=adjustment_id, version=version, key=key, digest=digest
            )
        else:
            await self._reject(
                outlet_id=outlet_id, adjustment_id=adjustment_id, version=version, key=key, digest=digest
            )
        return self._data, False

    @audit_log(
        "rider_pay.adjustment.approve",
        entity="rider_adjustment",
        entity_arg="adjustment_id",
        snapshot="_snap_adjustment",
    )
    async def _approve(
        self, *, outlet_id: uuid.UUID, adjustment_id: uuid.UUID, version: int, key: str, digest: str
    ) -> RiderAdjustment:
        session = self.uow.session
        row = self._checked(version)
        large = self.settings.RIDER_ADJUSTMENT_LARGE_PAISE
        if abs(row.amount_paise) > large and not self.can(Permission.RIDER_PAY_ADJUST_APPROVE_LARGE, outlet_id):
            raise AdjustmentLargeError(data={"large_paise": large})
        rider = (await lock_riders(session, [row.rider_id]))[row.rider_id]  # LOCK 2: the rider
        target = AdjustmentTarget(row.target)
        entry_id = uuid7()
        if target is AdjustmentTarget.CASH:
            if rider.cash_in_hand_paise + row.amount_paise < 0:
                raise AdjustmentInsufficientError(data={"cash_in_hand_paise": rider.cash_in_hand_paise})
            session.add(
                RiderCashEntry(
                    id=entry_id,
                    rider_id=rider.id,
                    outlet_id=outlet_id,
                    kind=C.ADJUSTMENT.value,
                    amount_paise=row.amount_paise,
                    adjustment_id=row.id,
                    note=row.reason[:300],
                    actor_id=self.actor.subject_id,
                )
            )
            _move_cash(rider, row.amount_paise)
            await session.flush()  # the cash row first: settled collections reference it
            if rider.cash_in_hand_paise == 0:  # nothing is with the rider any more (CHECK cash_held_since_matches)
                await session.execute(  # PERF: ix_rider_cash_ledger_held (partial)
                    update(RiderCashEntry)
                    .where(
                        RiderCashEntry.rider_id == rider.id,
                        RiderCashEntry.settlement_state == SettlementState.HELD.value,
                    )
                    .values(settlement_state=SettlementState.DEPOSITED.value, settled_by_id=entry_id)
                    .execution_options(synchronize_session=False)
                )
        else:
            if rider.earnings_balance_paise + row.amount_paise < 0:
                raise AdjustmentInsufficientError(data={"earnings_balance_paise": rider.earnings_balance_paise})
            session.add(
                RiderEarningEntry(
                    id=entry_id,
                    rider_id=rider.id,
                    outlet_id=outlet_id,
                    kind=EarningKind.ADJUSTMENT.value,
                    amount_paise=row.amount_paise,
                    adjustment_id=row.id,
                    breakdown={"reason": row.reason[:200]},
                    actor_id=self.actor.subject_id,
                )
            )
            rider.earnings_balance_paise += row.amount_paise
        row.decide(AdjustmentStatus.APPROVED, self.actor.subject_id)
        await session.flush()
        await session.refresh(row)  # the DB clock's decided_at, the new version
        self.uow.add_event(
            rider_pay_event(
                rider,
                RIDER_ADJUSTMENT_APPROVED,
                adjustment_id=str(row.id),
                entry_id=str(entry_id),
                target=target.value,
                amount_paise=row.amount_paise,
            )
        )
        await self._remember(row.id, key, digest, 200, adjustment_data(row))
        RIDER_ADJUSTMENTS.labels(target=target.value, decision="approved").inc()
        log.info("delivery.adjustment_approved", rider_id=str(rider.id), target=target.value)
        return row

    @audit_log(
        "rider_pay.adjustment.reject",
        entity="rider_adjustment",
        entity_arg="adjustment_id",
        snapshot="_snap_adjustment",
    )
    async def _reject(
        self, *, outlet_id: uuid.UUID, adjustment_id: uuid.UUID, version: int, key: str, digest: str
    ) -> RiderAdjustment:
        row = self._checked(version)
        row.decide(AdjustmentStatus.REJECTED, self.actor.subject_id)
        await self.uow.session.flush()
        await self.uow.session.refresh(row)
        await self._remember(row.id, key, digest, 200, adjustment_data(row))
        RIDER_ADJUSTMENTS.labels(target=row.target, decision="rejected").inc()
        return row

    async def adjustments(self, outlet_id: uuid.UUID, status: AdjustmentStatus | None, limit: int) -> list[Any]:
        """The outlet's adjustments, newest first (REQUESTED: the approval queue). PERF: ix_rider_adjustments_pending
        for REQUESTED; otherwise the outlet's rows by time (small table)."""
        stmt = select(RiderAdjustment).where(RiderAdjustment.outlet_id == outlet_id)
        if status is not None:
            stmt = stmt.where(RiderAdjustment.status == status.value)
        stmt = stmt.order_by(RiderAdjustment.created_at.desc()).limit(min(limit, ADJUSTMENT_LIST_MAX))
        return list((await self.uow.session.scalars(stmt)).all())


REVIEW = text("""
SELECT v.id, v.rider_id, a.name AS rider_name, v.amount_paise, v.shortfall_paise, v.reason_code, v.needs_review,
       v.actor_id AS counted_by, v.pos_shift_id, v.created_at,
       v.shortfall_paise + coalesce(sum(r.shortfall_paise), 0) AS open_paise, count(r.id) AS decisions
FROM rider_cash_ledger v
JOIN riders rd ON rd.id = v.rider_id
JOIN admin_users a ON a.id = rd.admin_user_id
LEFT JOIN rider_cash_ledger r ON r.related_id = v.id AND r.kind = 'RESOLUTION'
WHERE v.outlet_id = :o AND v.kind = 'VARIANCE'
  AND NOT EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = v.id)
GROUP BY v.id, a.name
HAVING (v.amount_paise < 0 AND v.shortfall_paise + coalesce(sum(r.shortfall_paise), 0) > 0)
    OR (v.amount_paise > 0 AND count(r.id) = 0)
ORDER BY v.created_at, v.id
LIMIT :n
""").bindparams(bindparam("o", type_=Uuid()))


EXPIRE = text("""
UPDATE rider_adjustments
SET status = 'EXPIRED', decided_at = now(), updated_at = now(), version = version + 1
WHERE id IN (SELECT id FROM rider_adjustments
             WHERE status = 'REQUESTED' AND expires_at <= now()
             ORDER BY expires_at LIMIT :n FOR UPDATE SKIP LOCKED)
RETURNING target
""")


async def expire_adjustments(uow: UnitOfWork, limit: int = ADJUSTMENT_LIST_MAX) -> int:
    """
    Requests past expires_at -> EXPIRED (the delivery.adjustments_expire job; nothing moves). A request being decided
    right now is locked: SKIP LOCKED leaves it to that decision (which refuses it as expired) or the next run.
    PERF: ix_rider_adjustments_expiry (partial). One statement.
    """
    rows = (await uow.session.execute(EXPIRE, {"n": limit})).all()
    for r in rows:
        RIDER_ADJUSTMENTS.labels(target=r.target, decision="expired").inc()
    await uow.commit()
    if rows:
        log.info("delivery.adjustments_expired", count=len(rows))
    return len(rows)
