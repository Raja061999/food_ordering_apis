"""
PURPOSE:    Rider COD cash (Phase 9c-1, ADR 0043): the collection at the door (in the delivery's DELIVERED transaction),
            the exposure-based cash limit, the deposit at the outlet counter into the cashier's open POS drawer
            (SETTLE / PARTIAL, variance, tracked shortfall), reversal while that drawer is still open, and the reads.
LAYER:      modules / delivery (application + domain)
DEPENDS ON: delivery (models, errors, events, riders), payments.capture (the ONE capture path), pos.drawer (the
            drawer: open shift FOR SHARE, the expected-cash formula), checkout.idempotency (staff keys), audit
USED BY:    delivery.handover (collect at deliver / confirm), delivery.dispatch + commands (the cash limit), delivery
            routers (rider: own cash; outlet: deposit / reverse / reads), admin_users.service (deactivation guard)

THE MODEL:
  - rider_cash_ledger rows are EFFECTS: amount_paise on cash_in_hand, shortfall_paise on shortfall_open. The rider
    row stores both sums (+ cash_held_since), changed only under the rider row lock in the same transaction as the
    rows: a read is one row; scripts/verify_rider_cash.py recounts them.
  - COLLECTION (+cod_due, HELD) at DELIVERED: the order's payment goes PENDING -> CAPTURED through payments.capture
    in the SAME UPDATE as its status change. Prepaid / zero cod_due: no row.
  - DEPOSIT SETTLE: the cashier counts everything. DEPOSIT row (-counted) + VARIANCE row (counted - balance) when
    they differ; cash_in_hand -> 0; a shortfall adds to shortfall_open (9c-2 resolves / deducts it); an overage is
    recorded and flagged needs_review (no credit). Every HELD collection -> DEPOSITED (settled_by = the settling row).
  - DEPOSIT PARTIAL: 0 < counted < balance; no variance; cash_in_hand -= counted; collections stay HELD.
  - REVERSAL: the exact negative of a DEPOSIT (and its VARIANCE), only while the deposit's POS shift is OPEN, once
    per original (UNIQUE), the collections it settled back to HELD, a RIDER_CASH_REVERSAL out of the drawer.
EXPOSURE (the cash limit, per outlet: Settings.cod_cash_limit): cash_in_hand + COD due on the rider's ACCEPTED /
  PICKED_UP deliveries + this delivery's cod_due. A COD delivery is refused when that reaches the limit; prepaid ones
  are never refused. Checked under the rider row lock (accept, assign, reassign, undo) and pre-filtered (no lock) in
  the candidate search. A dispatcher may override with dispatch:override_cash_limit and a reason (audited).
LOCK ORDER:
  - deliver / confirm: order -> delivery -> offer -> rider (unchanged; the collection rides the rider lock);
  - deposit / reversal: rider -> POS shift (FOR SHARE). They never lock orders or deliveries, and no path locks a
    shift before a rider, so the two families cannot deadlock (docs/CONCURRENCY.md).
IDEMPOTENCY (deposit): Idempotency-Key required, scope rider_cash, subject = the rider, owner = the cashier. The key
  is looked up UNDER the rider lock, so twenty taps with one key serialise on the rider row and nineteen replay the
  first answer; the key row is written in the deposit's own transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import Uuid, and_, bindparam, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope
from app.common.static_data.delivery import RIDER_HOLDING
from app.common.static_data.payment_methods import PaymentMethod
from app.common.static_data.permissions_catalogue import Permission
from app.common.static_data.pos import CashMovementKind, ShiftStatus
from app.common.static_data.rider_cash import (
    CASH_LIST_MAX,
    REVERSIBLE,
    RIDER_CASH_DEPOSITED,
    RIDER_CASH_REVERSED,
    RIDER_CASH_VARIANCE,
    SHIFT_LIST_MAX,
    CollectionProof,
    DepositMode,
    RiderCashKind,
    SettlementState,
    VarianceDirection,
)
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.metrics import (
    RIDER_CASH_DEPOSITS,
    RIDER_CASH_LIMIT_BLOCKS,
    RIDER_CASH_VARIANCE_PAISE,
    RIDER_CASH_VARIANCES,
)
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
from app.modules.delivery.errors import (
    CodAmountMismatchError,
    RiderCashBalanceChangedError,
    RiderCashLimitError,
    RiderCashNothingHeldError,
    RiderCashNotReversibleError,
    RiderCashSelfDepositError,
    VarianceReasonRequiredError,
)
from app.modules.delivery.events import rider_cash_event
from app.modules.delivery.models import Delivery, Rider, RiderCashEntry
from app.modules.delivery.riders import lock_riders
from app.modules.orders.models import Order
from app.modules.payments.capture import capture_values
from app.modules.pos.drawer import drawer_of, lock_shift_shared, open_shift_of
from app.modules.pos.errors import ShiftRequiredError
from app.modules.pos.models import PosCashMovement
from app.modules.rbac.effective import EffectivePermissions

log = get_logger()
SCOPE = IdempotencyScope.RIDER_CASH
_KEY_RE = re.compile(rf"^[A-Za-z0-9_-]{{{KEY_MIN},{KEY_MAX}}}$")
K = RiderCashKind


# ---------------------------------------------------------------------------------------------- the cash limit
async def cod_in_flight(session: AsyncSession, rider_id: uuid.UUID) -> int:
    """COD due on the rider's ACCEPTED / PICKED_UP deliveries (<= max_active rows).
    PERF: ix_deliveries_rider_holding."""
    total = await session.scalar(
        select(func.coalesce(func.sum(Delivery.cod_due_paise), 0)).where(
            Delivery.rider_id == rider_id, Delivery.status.in_(sorted(RIDER_HOLDING))
        )
    )
    return int(total or 0)


async def check_cash_limit(
    session: AsyncSession, settings: Settings, rider: Rider, cod_due: int, *, at: str, override: bool = False
) -> None:
    """
    The rider row is LOCKED by the caller. A COD delivery (cod_due > 0) whose exposure reaches the outlet's limit is
    refused (409 RIDER_CASH_LIMIT, with the figures), unless `override` (the caller checked the permission and has a
    reason). Prepaid: no statement at all.
    """
    if cod_due <= 0:
        return
    limit = settings.cod_cash_limit(rider.home_outlet_id)
    exposure = rider.cash_in_hand_paise + await cod_in_flight(session, rider.id) + cod_due
    if exposure < limit:
        return
    if override:
        RIDER_CASH_LIMIT_BLOCKS.labels(at="override").inc()
        log.info("delivery.cash_limit_overridden", rider_id=str(rider.id), exposure_paise=exposure, limit_paise=limit)
        return
    RIDER_CASH_LIMIT_BLOCKS.labels(at=at).inc()
    raise RiderCashLimitError(
        "This rider is at the cash-on-delivery limit; they must hand cash in first (or a dispatcher overrides).",
        data={"exposure_paise": exposure, "limit_paise": limit, "cash_in_hand_paise": rider.cash_in_hand_paise},
    )


# ---------------------------------------------------------------------------------------------- balances
def _move_cash(rider: Rider, delta: int) -> None:
    """cash_in_hand += delta (rider row locked); "held since" follows 0 -> >0 and back to 0."""
    before = rider.cash_in_hand_paise
    after = before + delta
    rider.cash_in_hand_paise = after
    if before == 0 and after > 0:
        rider.cash_held_since = func.now()  # the DB clock
        rider.cash_hold_alerted_at = None
    elif after == 0:
        rider.cash_held_since = None
        rider.cash_hold_alerted_at = None


# ---------------------------------------------------------------------------------------------- the collection
async def collect_cod(
    session: AsyncSession,
    order: Order,
    delivery: Delivery,
    rider: Rider,
    *,
    actor_id: uuid.UUID,
    proof: CollectionProof,
    reason_code: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """
    At DELIVERED (order, delivery and rider rows locked, in that order): the COD cash is in the rider's hand.
    Writes the COLLECTION row and the rider's balance; returns the order's capture values for the caller to merge
    into the order's status UPDATE (one statement). Prepaid / nothing due: no row, {} returned.
    """
    cod = delivery.cod_due_paise
    if cod <= 0:
        return {}
    # RULE (D2): cod_due == what the order still owes in cash (its payable; the wallet part was captured at checkout)
    remaining = order.payable_paise - (order.captured_paise - order.wallet_applied_paise)
    if order.payment_method != PaymentMethod.COD or remaining != cod:
        log.error("delivery.cod_amount_mismatch", delivery_id=str(delivery.id), order_id=str(order.id))
        raise CodAmountMismatchError("The cash due on this delivery does not match the order; ask the dispatcher.")
    values = capture_values(order, cod)  # PENDING -> CAPTURED (payments.capture: the one path)
    session.add(
        RiderCashEntry(
            id=uuid7(),
            rider_id=rider.id,
            outlet_id=rider.home_outlet_id,
            kind=K.COLLECTION.value,
            amount_paise=cod,
            delivery_id=delivery.id,
            order_id=order.id,
            proof=proof.value,
            settlement_state=SettlementState.HELD.value,
            reason_code=reason_code,
            note=note,
            actor_id=actor_id,
        )
    )
    _move_cash(rider, cod)
    return values


# ---------------------------------------------------------------------------------------------- the desk
@dataclass(frozen=True, slots=True)
class DepositRequest:
    counted_paise: int
    expected_balance_paise: int
    mode: DepositMode
    reason_code: str | None = None
    note: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "counted_paise": self.counted_paise,
            "expected_balance_paise": self.expected_balance_paise,
            "mode": self.mode.value,
            "reason_code": self.reason_code,
            "note": self.note,
        }


def entry_view(e: RiderCashEntry) -> dict[str, Any]:
    return {
        "id": str(e.id),
        "rider_id": str(e.rider_id),
        "kind": e.kind,
        "amount_paise": e.amount_paise,
        "shortfall_paise": e.shortfall_paise,
        "delivery_id": str(e.delivery_id) if e.delivery_id else None,
        "order_id": str(e.order_id) if e.order_id else None,
        "proof": e.proof,
        "settlement_state": e.settlement_state,
        "settled_by_id": str(e.settled_by_id) if e.settled_by_id else None,
        "pos_shift_id": str(e.pos_shift_id) if e.pos_shift_id else None,
        "related_id": str(e.related_id) if e.related_id else None,
        "reverses_id": str(e.reverses_id) if e.reverses_id else None,
        "reason_code": e.reason_code,
        "needs_review": e.needs_review,
        "actor_id": str(e.actor_id),
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


class RiderCashDesk:
    """An outlet's rider cash: deposits into a cashier's drawer, reversals, reads (see module docstring)."""

    def __init__(
        self,
        uow: UnitOfWork,
        container: AppContainer,
        actor: Principal,
        permissions: EffectivePermissions,
        *,
        faults: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor
        self.permissions = permissions
        self.faults = faults  # tests only: the SIGKILL worker blocks at "before_commit" (every write done)
        self._rider: Rider | None = None

    # ------------------------------------------------------------------ snapshots (audit)
    async def _snap_rider(self, rider_id: uuid.UUID) -> dict[str, Any] | None:
        r = await self.uow.session.get(Rider, rider_id, populate_existing=True)
        if r is None:
            return None
        return {"cash_in_hand_paise": r.cash_in_hand_paise, "shortfall_open_paise": r.shortfall_open_paise}

    async def _snap_entry(self, entry_id: uuid.UUID) -> dict[str, Any] | None:
        e = await self.uow.session.get(RiderCashEntry, entry_id)
        if e is None:
            return None
        reversed_by = await self.uow.session.scalar(select(RiderCashEntry.id).where(RiderCashEntry.reverses_id == e.id))
        return {"kind": e.kind, "amount_paise": e.amount_paise, "reversed_by": reversed_by}

    async def _locked_rider(self, outlet_id: uuid.UUID, rider_id: uuid.UUID) -> Rider:
        """LOCK 1: the rider row. Another outlet's rider is "not found" (the cash belongs to the home outlet)."""
        rider = (await lock_riders(self.uow.session, [rider_id])).get(rider_id)
        if rider is None or rider.home_outlet_id != outlet_id:
            raise NotFoundError("Rider not found")
        return rider

    # ------------------------------------------------------------------ deposit
    def body_hash(self, rider_id: uuid.UUID, req: DepositRequest) -> str:
        return request_hash(SCOPE, {"op": "deposit", "rider_id": str(rider_id), "body": req.as_json()})

    async def deposit(
        self, *, outlet_id: uuid.UUID, rider_id: uuid.UUID, key: str, req: DepositRequest
    ) -> dict[str, Any]:
        """The cashier takes the rider's cash. Returns the response data (the same for every replay of the key)."""
        if not _KEY_RE.match(key):
            raise InvalidInputError(f"Idempotency-Key must be {KEY_MIN}-{KEY_MAX} characters of A-Z a-z 0-9 _ -")
        body_hash = self.body_hash(rider_id, req)
        self._rider = await self._locked_rider(outlet_id, rider_id)  # LOCK 1: same-key taps serialise here
        claim = await IdempotencyStore(self.uow.session).staff_lookup(
            self.actor.subject_id, SCOPE, rider_id, key, body_hash
        )
        if claim.row is not None:  # a replay: the first answer, nothing written (and no audit row)
            await self.uow.rollback()
            assert claim.row.response_body is not None  # noqa: S101 - born COMPLETED
            return dict(claim.row.response_body)
        data = await self._deposit(outlet_id=outlet_id, rider_id=rider_id, key=key, body_hash=body_hash, req=req)
        RIDER_CASH_DEPOSITS.labels(mode=req.mode.value).inc()
        variance = int(data["variance_paise"])
        if variance:
            direction = VarianceDirection.OVER if variance > 0 else VarianceDirection.SHORT
            RIDER_CASH_VARIANCES.labels(direction=direction.value).inc()
            RIDER_CASH_VARIANCE_PAISE.labels(direction=direction.value).inc(abs(variance))
        return data

    def _checked(self, balance: int, req: DepositRequest) -> tuple[int, int]:
        """(counted, variance) once the request is valid against the LOCKED balance (see module docstring)."""
        if balance == 0:
            raise RiderCashNothingHeldError()
        if req.expected_balance_paise != balance:
            raise RiderCashBalanceChangedError(
                "The rider's balance changed since you looked: check it again.", data={"cash_in_hand_paise": balance}
            )
        counted = req.counted_paise
        if counted < 0 or counted > self.settings.RIDER_CASH_MAX_DEPOSIT_PAISE:
            raise InvalidInputError(f"counted_paise must be 0..{self.settings.RIDER_CASH_MAX_DEPOSIT_PAISE}.")
        if req.mode is DepositMode.PARTIAL:
            if not 0 < counted < balance:
                raise InvalidInputError("A PARTIAL deposit is more than 0 and less than the balance; else SETTLE.")
            return counted, 0
        variance = counted - balance
        if variance and not req.reason_code:
            raise VarianceReasonRequiredError(f"The count is off by {variance} paise; choose a reason.")
        return counted, variance

    @audit_log("rider_cash.deposit", entity="rider", entity_arg="rider_id", snapshot="_snap_rider")
    async def _deposit(
        self, *, outlet_id: uuid.UUID, rider_id: uuid.UUID, key: str, body_hash: str, req: DepositRequest
    ) -> dict[str, Any]:
        session = self.uow.session
        rider = self._rider  # the row locked by deposit() (no second read)
        assert rider is not None and rider.id == rider_id  # noqa: S101
        if rider.admin_user_id == self.actor.subject_id:
            raise RiderCashSelfDepositError()  # four eyes: a rider never counts their own cash in
        shift = await open_shift_of(session, outlet_id, self.actor.subject_id, share=True)  # LOCK 2: FOR SHARE
        if shift is None:
            raise ShiftRequiredError("Open your POS shift at this outlet to take a rider's cash.")
        counted, variance = self._checked(rider.cash_in_hand_paise, req)
        threshold = self.settings.RIDER_CASH_VARIANCE_REVIEW_PAISE
        needs_review = variance > 0 or abs(variance) > threshold
        deposit_id = uuid7() if counted > 0 else None
        variance_id = uuid7() if variance else None
        rows = []
        if deposit_id is not None:
            rows.append(
                RiderCashEntry(
                    id=deposit_id,
                    rider_id=rider.id,
                    outlet_id=outlet_id,
                    kind=K.DEPOSIT.value,
                    amount_paise=-counted,
                    pos_shift_id=shift.id,
                    note=req.note if variance_id is None else None,
                    actor_id=self.actor.subject_id,
                )
            )
        if variance_id is not None:
            rows.append(
                RiderCashEntry(
                    id=variance_id,
                    rider_id=rider.id,
                    outlet_id=outlet_id,
                    kind=K.VARIANCE.value,
                    amount_paise=variance,
                    shortfall_paise=max(-variance, 0),
                    pos_shift_id=shift.id,
                    related_id=deposit_id,
                    reason_code=req.reason_code,
                    note=req.note,
                    needs_review=needs_review,
                    actor_id=self.actor.subject_id,
                )
            )
        session.add_all(rows)
        await session.flush()  # the ledger rows first: the drawer row and the settled collections reference them
        settling = deposit_id or variance_id
        if req.mode is DepositMode.SETTLE:
            await session.execute(  # PERF: ix_rider_cash_ledger_held (partial)
                update(RiderCashEntry)
                .where(
                    RiderCashEntry.rider_id == rider.id,
                    RiderCashEntry.settlement_state == SettlementState.HELD.value,
                )
                .values(settlement_state=SettlementState.DEPOSITED.value, settled_by_id=settling)
                .execution_options(synchronize_session=False)
            )
        if deposit_id is not None:
            session.add(
                PosCashMovement(
                    shift_id=shift.id,
                    kind=CashMovementKind.RIDER_CASH_DEPOSIT.value,
                    amount_paise=counted,
                    reason="rider COD cash deposit",
                    actor_id=self.actor.subject_id,
                    rider_cash_entry_id=deposit_id,
                )
            )
        _move_cash(rider, variance - counted)  # SETTLE: -> 0; PARTIAL: balance - counted
        rider.shortfall_open_paise += max(-variance, 0)
        await session.flush()  # the rider's UPDATE (version + 1: the events' aggregate_version)
        common = {
            "deposit_id": str(deposit_id) if deposit_id else None,
            "variance_id": str(variance_id) if variance_id else None,
            "pos_shift_id": str(shift.id),
        }
        self.uow.add_event(
            rider_cash_event(
                rider,
                RIDER_CASH_DEPOSITED,
                mode=req.mode.value,
                counted_paise=counted,
                variance_paise=variance,
                **common,
            )
        )
        if variance_id is not None:
            direction = VarianceDirection.OVER if variance > 0 else VarianceDirection.SHORT
            self.uow.add_event(
                rider_cash_event(
                    rider,
                    RIDER_CASH_VARIANCE,
                    direction=direction.value,
                    variance_paise=variance,
                    reason_code=req.reason_code,
                    needs_review=needs_review,
                    **common,
                )
            )
        data: dict[str, Any] = {
            "rider_id": str(rider.id),
            "mode": req.mode.value,
            "counted_paise": counted,
            "variance_paise": variance,
            "needs_review": bool(variance_id) and needs_review,
            "cash_in_hand_paise": rider.cash_in_hand_paise,
            "shortfall_open_paise": rider.shortfall_open_paise,
            **common,
        }
        ttl = timedelta(hours=self.settings.IDEMPOTENCY_KEY_TTL_HOURS)
        if not await IdempotencyStore(session).staff_insert_completed(
            self.actor.subject_id, SCOPE, rider.id, key, body_hash, 200, data, ttl
        ):  # pragma: no cover - the key was looked up under the rider lock; only a bug gets here
            raise IdempotencyInProgressError()
        log.info("delivery.cash_deposited", rider_id=str(rider.id), mode=req.mode.value, variance_paise=variance)
        if self.faults is not None:
            await self.faults("before_commit")
        return data

    # ------------------------------------------------------------------ reversal
    @audit_log("rider_cash.reverse", entity="rider_cash_entry", entity_arg="entry_id", snapshot="_snap_entry")
    async def reverse(self, *, outlet_id: uuid.UUID, entry_id: uuid.UUID, reason: str) -> list[RiderCashEntry]:
        """The exact negative of a DEPOSIT (+ its VARIANCE), while its POS shift is open (see module docstring)."""
        session = self.uow.session
        entry = await session.get(RiderCashEntry, entry_id)
        if entry is None or entry.outlet_id != outlet_id:
            raise NotFoundError("Cash entry not found")
        rider = (await lock_riders(session, [entry.rider_id]))[entry.rider_id]  # LOCK 1: the rider
        if RiderCashKind(entry.kind) not in REVERSIBLE:
            raise RiderCashNotReversibleError("Only a deposit (or a settle's variance) can be reversed.")
        if entry.kind == K.VARIANCE and entry.related_id is not None:
            raise RiderCashNotReversibleError("Reverse the deposit this variance belongs to.")
        group = [entry]
        if entry.kind == K.DEPOSIT:
            group += list(
                (
                    await session.scalars(  # PERF: ix_rider_cash_ledger_related
                        select(RiderCashEntry).where(RiderCashEntry.related_id == entry.id)
                    )
                ).all()
            )
        ids = [e.id for e in group]
        hit = await session.scalar(  # already reversed, or (9c-2a) its variance already has a reviewer's decision
            select(RiderCashEntry.kind)
            .where(
                or_(
                    RiderCashEntry.reverses_id.in_(ids),
                    and_(RiderCashEntry.related_id.in_(ids), RiderCashEntry.kind == K.RESOLUTION.value),
                )
            )
            .limit(1)
        )
        if hit == K.RESOLUTION:
            raise RiderCashNotReversibleError(
                "A reviewer already decided on this variance: correct it with an adjustment."
            )
        if hit is not None:
            raise RiderCashNotReversibleError("This entry was already reversed.")
        assert entry.pos_shift_id is not None  # noqa: S101 - CHECK deposit_amount / variance_amount
        shift = await lock_shift_shared(session, entry.pos_shift_id)  # LOCK 2: the deposit's drawer, FOR SHARE
        if shift is None or shift.status != ShiftStatus.OPEN:
            raise RiderCashNotReversibleError("Its POS shift is closed: that correction is an adjustment.")
        counted = -entry.amount_paise if entry.kind == K.DEPOSIT else 0
        if counted and (await drawer_of(session, shift))["expected_cash_paise"] < counted:
            raise RiderCashNotReversibleError("The drawer no longer holds that much cash.")
        shortfall_after = rider.shortfall_open_paise - sum(e.shortfall_paise for e in group)
        if shortfall_after < 0:
            raise RiderCashNotReversibleError("Part of this shortfall was already resolved: use an adjustment.")
        reversals = [
            RiderCashEntry(
                id=uuid7(),
                rider_id=rider.id,
                outlet_id=outlet_id,
                kind=K.REVERSAL.value,
                amount_paise=-e.amount_paise,
                shortfall_paise=-e.shortfall_paise,
                reverses_id=e.id,
                pos_shift_id=e.pos_shift_id,
                note=reason,
                actor_id=self.actor.subject_id,
            )
            for e in group
        ]
        session.add_all(reversals)
        await session.flush()  # ledger rows first (the drawer row references the deposit's reversal)
        await session.execute(  # the collections this settle covered are with the rider again
            update(RiderCashEntry)
            .where(RiderCashEntry.settled_by_id.in_(ids))
            .values(settlement_state=SettlementState.HELD.value, settled_by_id=None)
            .execution_options(synchronize_session=False)
        )
        if counted:
            session.add(
                PosCashMovement(
                    shift_id=shift.id,
                    kind=CashMovementKind.RIDER_CASH_REVERSAL.value,
                    amount_paise=counted,
                    reason="rider COD cash deposit reversed",
                    actor_id=self.actor.subject_id,
                    rider_cash_entry_id=reversals[0].id,
                )
            )
        _move_cash(rider, sum(r.amount_paise for r in reversals))
        rider.shortfall_open_paise = shortfall_after
        await session.flush()
        self.uow.add_event(
            rider_cash_event(
                rider,
                RIDER_CASH_REVERSED,
                reversed_ids=[str(i) for i in ids],
                reversal_ids=[str(r.id) for r in reversals],
                pos_shift_id=str(shift.id),
            )
        )
        log.info("delivery.cash_reversed", rider_id=str(rider.id), entries=len(ids))
        return reversals

    # ------------------------------------------------------------------ reads
    def can(self, permission: Permission, outlet_id: uuid.UUID) -> bool:
        return self.permissions.allows(permission, str(outlet_id))

    async def holding(
        self, outlet_id: uuid.UUID, *, after: tuple[int, uuid.UUID] | None, limit: int
    ) -> tuple[list[Any], dict[str, int]]:
        """
        The outlet's riders holding cash, most first, keyset-paged on (cash DESC, id); the totals are a SEPARATE
        aggregate over the outlet's riders (never derived from the page). PERF: ix_riders_holding_cash (partial),
        ix_riders_home_outlet.
        """
        from app.modules.admin_users.models import AdminUser  # noqa: PLC0415 - staff names for the counter screen

        page = (
            select(
                Rider.id,
                Rider.admin_user_id,
                AdminUser.name,
                Rider.cash_in_hand_paise,
                Rider.shortfall_open_paise,
                Rider.cash_held_since,
                Rider.on_duty,
            )
            .join(AdminUser, AdminUser.id == Rider.admin_user_id)
            .where(Rider.home_outlet_id == outlet_id, Rider.cash_in_hand_paise > 0)
        )
        if after is not None:
            cash, rid = after
            # one index range (cash <= c) minus the rows at c already shown: no OR across two ranges (EXPLAIN 9c-1)
            page = page.where(
                Rider.cash_in_hand_paise <= cash, ~((Rider.cash_in_hand_paise == cash) & (Rider.id <= rid))
            )
        rows = list(
            (await self.uow.session.execute(page.order_by(Rider.cash_in_hand_paise.desc(), Rider.id).limit(limit + 1)))
            .tuples()
            .all()
        )
        hours = self.settings.RIDER_CASH_MAX_HOLD_HOURS
        totals = (
            await self.uow.session.execute(
                text("""
                SELECT count(*) FILTER (WHERE cash_in_hand_paise > 0) AS riders_holding,
                       coalesce(sum(cash_in_hand_paise), 0) AS cash_in_hand_paise,
                       count(*) FILTER (WHERE shortfall_open_paise > 0) AS riders_short,
                       coalesce(sum(shortfall_open_paise), 0) AS shortfall_open_paise,
                       count(*) FILTER (WHERE cash_held_since < now() - make_interval(hours => :h)) AS held_too_long
                FROM riders WHERE home_outlet_id = :o
                """).bindparams(bindparam("o", type_=Uuid())),
                {"o": outlet_id, "h": hours},
            )
        ).one()
        return rows, {k: int(v) for k, v in totals._mapping.items()}

    async def entries(self, outlet_id: uuid.UUID, rider_id: uuid.UUID, limit: int) -> list[RiderCashEntry]:
        """A rider's ledger, newest first (the reversal screen). PERF: ix_rider_cash_ledger_rider."""
        rider = await self.uow.session.get(Rider, rider_id)
        if rider is None or rider.home_outlet_id != outlet_id:
            raise NotFoundError("Rider not found")
        rows = await self.uow.session.scalars(
            select(RiderCashEntry)
            .where(RiderCashEntry.rider_id == rider_id)
            .order_by(RiderCashEntry.created_at.desc(), RiderCashEntry.id.desc())
            .limit(min(limit, CASH_LIST_MAX))
        )
        return list(rows.all())

    async def shifts(self, outlet_id: uuid.UUID, rider_id: uuid.UUID, limit: int) -> list[Any]:
        """A rider's shifts, newest first, with collected / deposited / variance / reversed. See shift_cash()."""
        rider = await self.uow.session.get(Rider, rider_id)
        if rider is None or rider.home_outlet_id != outlet_id:
            raise NotFoundError("Rider not found")
        return await shift_cash(self.uow.session, rider_id, min(limit, SHIFT_LIST_MAX))


SHIFT_CASH = text("""
WITH s AS (
    SELECT id, started_at, ended_at, lead(started_at) OVER (ORDER BY started_at) AS next_start
    FROM rider_shifts WHERE rider_id = :r
)
SELECT s.id, s.started_at, s.ended_at,
       coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'COLLECTION'), 0) AS collected_paise,
       coalesce(-sum(l.amount_paise) FILTER (WHERE l.kind = 'DEPOSIT'), 0) AS deposited_paise,
       coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'VARIANCE'), 0) AS variance_paise,
       coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'REVERSAL'), 0) AS reversed_paise,
       count(l.id) FILTER (WHERE l.kind = 'COLLECTION') AS collections
FROM s
LEFT JOIN rider_cash_ledger l
       ON l.rider_id = :r AND l.created_at >= s.started_at AND l.created_at < coalesce(s.next_start, 'infinity')
GROUP BY s.id, s.started_at, s.ended_at
ORDER BY s.started_at DESC
LIMIT :n
""").bindparams(bindparam("r", type_=Uuid()))


async def shift_cash(session: AsyncSession, rider_id: uuid.UUID, limit: int) -> list[Any]:
    """
    Per rider shift: a shift owns every entry from its start until the NEXT shift starts, so cash handed in after
    going off duty (the usual case: the rider rides back, ends the shift, then queues at the counter) counts for the
    shift it came from. One statement. PERF: ix_rider_shifts_rider, ix_rider_cash_ledger_rider.
    """
    return list((await session.execute(SHIFT_CASH, {"r": rider_id, "n": limit})).all())


TODAY = text("""
SELECT l.kind, coalesce(sum(l.amount_paise), 0) AS amount_paise, count(*) AS n
FROM rider_cash_ledger l
JOIN outlets o ON o.id = :o
WHERE l.rider_id = :r
  AND l.created_at >= (date_trunc('day', now() AT TIME ZONE o.timezone) AT TIME ZONE o.timezone)
GROUP BY l.kind
""").bindparams(bindparam("r", type_=Uuid()), bindparam("o", type_=Uuid()))


async def my_cash(session: AsyncSession, rider: Rider) -> dict[str, Any]:
    """
    GET /rider/cash: the caller's own balances + today's figures ("today" = the home outlet's local date, DB clock).
    Two statements after the profile. PERF: ix_rider_cash_ledger_rider.
    """
    today = {
        row.kind: (int(row.amount_paise), int(row.n))
        for row in (await session.execute(TODAY, {"r": rider.id, "o": rider.home_outlet_id})).all()
    }
    entries = (
        await session.scalars(
            select(RiderCashEntry)
            .where(RiderCashEntry.rider_id == rider.id)
            .order_by(RiderCashEntry.created_at.desc(), RiderCashEntry.id.desc())
            .limit(CASH_LIST_MAX)
        )
    ).all()
    return {
        "cash_in_hand_paise": rider.cash_in_hand_paise,
        "shortfall_open_paise": rider.shortfall_open_paise,
        "cash_held_since": rider.cash_held_since,
        "limit_paise": None,
        "today": {
            "collected_paise": today.get(K.COLLECTION.value, (0, 0))[0],
            "collections": today.get(K.COLLECTION.value, (0, 0))[1],
            "deposited_paise": -today.get(K.DEPOSIT.value, (0, 0))[0],
            "variance_paise": today.get(K.VARIANCE.value, (0, 0))[0],
            "reversed_paise": today.get(K.REVERSAL.value, (0, 0))[0],
        },
        "entries": list(entries),
    }


# ---------------------------------------------------------------------------------------------- deactivation
async def staff_cash_holding(session: AsyncSession, admin_user_id: uuid.UUID) -> Rider | None:
    """
    admin_users.deactivate: the staff member's rider profile, LOCKED, when it still holds cash or owes a shortfall
    (else None). Lock order there: the admin_user row, then this rider row (no path locks them the other way).
    """
    rider: Rider | None = await session.scalar(
        select(Rider).where(Rider.admin_user_id == admin_user_id).with_for_update()
    )
    if rider is None or (rider.cash_in_hand_paise == 0 and rider.shortfall_open_paise == 0):
        return None
    return rider
