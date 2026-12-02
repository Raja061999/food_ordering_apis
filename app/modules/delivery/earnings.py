"""
PURPOSE:    Rider earnings (Phase 9c-2a, ADR 0044): what one delivery pays its rider (EarningRule, a Strategy over an
            outlet's versioned rate card), the write the `rider-earnings` consumer makes for a finished delivery, the
            deliveries waiting for a card (rider_earnings_pending) and their pricing, the rate cards (publish / list)
            and the earnings reads (the rider's own, a manager's view of one rider).
LAYER:      modules / delivery (domain + application)
DEPENDS ON: delivery (models, events, riders), core.locks, static_data.rider_pay, audit
USED BY:    delivery.earnings_consumer (record_earning), delivery.settlement (deductible), delivery.pay_jobs (the
            pending sweep), delivery routers (router_rider: GET /rider/earnings; router_pay: rate cards, earnings)

THE PAY (integers only: paise, metres, basis points; recomputable from the stored row + its card):
  DELIVERED: base + per_km x max(0, road_m - included_m) / 1000, rounded half up to the paisa, where
             road_m = straight_m x road_factor_bp / 10000 (rounded half up). straight_m is the DELIVERY's stored
             outlet -> drop-off geodesic distance, measured once in the finishing UPDATE (pay_facts). "Road km" is
             therefore an ESTIMATE (straight line x the card's factor); the rider's GPS path is never used (noisy,
             private, gameable).
  FAILED:    the card's failed_attempt_paise ONLY if the attempt at the door was proven at the fail (attempt_proven:
             a door reason + a fresh fix within DELIVERY_ATTEMPT_RADIUS_M of the drop-off); otherwise 0 (an
             EARNINGS adjustment can grant it after a human looked).
  WHICH CARD: the delivery outlet's newest card with effective_from <= the delivery's finished_at (the DELIVERED /
             FAILED instant), never the consumer's clock. The EARNING stores rate_card_id and every input
             (breakdown), so a later card never changes it (cards are append-only; the verifier re-prices it).
  NO CARD:   nothing is written to the (append-only) ledger: the delivery waits in rider_earnings_pending (metric
             rider_earnings_total{outcome="pending"}, gauge rider_earnings_pending, an alert) and is priced when a
             card covering its finished_at appears: the publish path prices up to PENDING_BATCH_MAX in its own
             transaction, the delivery.earnings_pending sweep the rest. A card may be back-dated only BEFORE the
             outlet's earliest card (it then covers waiting deliveries only: everything after the earliest card was
             already priced by a card that stays in force).
  LEGACY:    a delivery finished before 9c-2a (straight_m NULL) is never paid by this path (the consumer group starts
             at the earliest retained offset: old events are acknowledged, not priced).
  CANCELLED deliveries never reach the write (a cancelled delivery was never ridden).
LOCKS: the outlet's rate-card advisory lock FIRST (SHARED to price, EXCLUSIVE to publish / sweep: "the card in force at
  t" cannot change between reading it and committing the earning), then rider rows (in id order, all at once).
EXACTLY ONCE: the consumer's dedupe marker, an existence check under the rider lock, and UNIQUE (delivery_id, kind) as
  the backstop (an at-least-once redelivery without the marker still cannot pay twice).
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ARRAY, Uuid, bindparam, delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7
from app.common.static_data.delivery import DeliveryStatus
from app.common.static_data.rider_pay import (
    EARNINGS_LIST_MAX,
    PENDING_BATCH_MAX,
    RATE_CARD_LIST_MAX,
    RIDER_EARNING_RECORDED,
    STRAIGHT_MAX_M,
    EarningKind,
    EarningOutcome,
    PendingReason,
)
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.locks import AdvisoryNamespace, advisory_xact_lock, advisory_xact_lock_shared
from app.core.logging import get_logger
from app.core.metrics import RIDER_EARNINGS, RIDER_EARNINGS_PAISE
from app.core.uow import UnitOfWork
from app.messaging.retry_policy import NonRetryableError
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.delivery.errors import RateCardConflictError
from app.modules.delivery.events import rider_pay_event
from app.modules.delivery.models import Rider, RiderEarningEntry, RiderEarningPending, RiderRateCard
from app.modules.delivery.riders import lock_riders

log = get_logger()
K = EarningKind
_PAID: frozenset[str] = frozenset({DeliveryStatus.DELIVERED.value, DeliveryStatus.FAILED.value})


# ---------------------------------------------------------------------------------------------- the rule (pure)
@dataclass(frozen=True, slots=True)
class RateTerms:
    """A rate card's numbers (a RiderRateCard row, or a test's)."""

    base_paise: int
    per_km_paise: int
    included_m: int
    failed_attempt_paise: int
    road_factor_bp: int

    @classmethod
    def of(cls, card: RiderRateCard) -> RateTerms:
        return cls(card.base_paise, card.per_km_paise, card.included_m, card.failed_attempt_paise, card.road_factor_bp)


@dataclass(frozen=True, slots=True)
class Earning:
    amount_paise: int
    breakdown: dict[str, Any]


def _half_up_div(numerator: int, denominator: int) -> int:
    """round(numerator / denominator) half up, for numerator >= 0 (integers only)."""
    return (2 * numerator + denominator) // (2 * denominator)


class EarningRule(ABC):
    """
    PATTERN:      Strategy.
    WHY:          How a delivery is paid is a business policy that will change (surge, zones, per-vehicle rates,
                  incentives); the consumer, the ledger and the verifier only need "this delivery, this card ->
                  amount + breakdown". A new policy is a new class, not an edit of the write path.
    HOW TO EXTEND: subclass, implement price() (pure, integers only, deterministic: the verifier recomputes it);
                  choose it in earning_rule(). A rule needing more inputs adds them to the card (a new card version),
                  never to settings, so old earnings stay recomputable.
    USED BY:      record_earning (the rider-earnings consumer), tests; verify_rider_earnings mirrors DistanceRateCard
                  in SQL (a change here changes that check too).
    """

    name: str

    @abstractmethod
    def price(
        self, terms: RateTerms, outcome: EarningOutcome, straight_m: int, attempt_proven: bool = False
    ) -> Earning:
        """The pay for one finished delivery (amount >= 0); every input is copied into the breakdown."""


class DistanceRateCard(EarningRule):
    """DELIVERED: base + per road km beyond the included distance; FAILED: the failed-attempt pay (module docstring)."""

    name = "DISTANCE_RATE_CARD"

    def price(
        self, terms: RateTerms, outcome: EarningOutcome, straight_m: int, attempt_proven: bool = False
    ) -> Earning:
        if straight_m < 0:
            raise ValueError("a distance is never negative")
        if outcome is EarningOutcome.FAILED:
            paid = terms.failed_attempt_paise if attempt_proven else 0
            return Earning(
                paid,
                {
                    "outcome": outcome.value,
                    "straight_m": straight_m,
                    "attempt_proven": attempt_proven,
                    "failed_attempt_paise": terms.failed_attempt_paise,
                },
            )
        road_m = _half_up_div(straight_m * terms.road_factor_bp, 10_000)
        extra_m = max(0, road_m - terms.included_m)
        distance_paise = _half_up_div(extra_m * terms.per_km_paise, 1000)
        return Earning(
            terms.base_paise + distance_paise,
            {
                "outcome": outcome.value,
                "base_paise": terms.base_paise,
                "straight_m": straight_m,
                "road_factor_bp": terms.road_factor_bp,
                "road_m": road_m,
                "included_m": terms.included_m,
                "extra_m": extra_m,
                "per_km_paise": terms.per_km_paise,
                "distance_paise": distance_paise,
            },
        )


def earning_rule() -> EarningRule:
    """The rule in force (one today). Kept a function so a policy switch is one place."""
    return DistanceRateCard()


def deductible(rider: Rider, settings: Settings) -> int:
    """
    How much a DEDUCT may take now: RIDER_DEDUCTION_MAX_PCT of this pay period's earnings, minus what this period
    already deducted, never more than the balance, never negative. PURE (the rider row is locked by the caller).
    """
    cap = rider.earned_period_paise * settings.RIDER_DEDUCTION_MAX_PCT // 100 - rider.deducted_period_paise
    return max(0, min(rider.earnings_balance_paise, cap))


# ---------------------------------------------------------------------------------------------- the write
FACTS = text("""
SELECT d.id, d.status, d.rider_id, d.outlet_id, d.finished_at, d.straight_m, d.attempt_proven
FROM deliveries d WHERE d.id = ANY(:ids)
""").bindparams(bindparam("ids", type_=ARRAY(Uuid())))


async def lock_rate_cards(session: AsyncSession, outlet_id: uuid.UUID, *, exclusive: bool) -> None:
    """The outlet's rate-card advisory lock (see the module docstring); released at COMMIT / ROLLBACK."""
    lock = advisory_xact_lock if exclusive else advisory_xact_lock_shared
    await lock(session, AdvisoryNamespace.RIDER_RATE_CARDS, f"outlet:{outlet_id}")


async def card_in_force(session: AsyncSession, outlet_id: uuid.UUID, at: datetime) -> RiderRateCard | None:
    """The outlet's newest card with effective_from <= at. PERF: uq_rider_rate_cards_outlet_from (backward probe)."""
    card: RiderRateCard | None = await session.scalar(
        select(RiderRateCard)
        .where(RiderRateCard.outlet_id == outlet_id, RiderRateCard.effective_from <= at)
        .order_by(RiderRateCard.effective_from.desc())
        .limit(1)
    )
    return card


async def _write_earning(uow: UnitOfWork, rider: Rider, facts: Any, card: RiderRateCard) -> RiderEarningEntry | None:
    """The EARNING + the balance (the rider is LOCKED by the caller). None = already paid (a duplicate)."""
    session = uow.session
    paid = await session.scalar(  # PERF: uq_rider_earnings_ledger_delivery_kind
        select(RiderEarningEntry.id).where(
            RiderEarningEntry.delivery_id == facts.id, RiderEarningEntry.kind == K.EARNING.value
        )
    )
    if paid is not None:
        return None
    outcome = EarningOutcome(facts.status)
    proven = bool(facts.attempt_proven)
    earning = earning_rule().price(RateTerms.of(card), outcome, facts.straight_m, proven)
    entry = RiderEarningEntry(
        id=uuid7(),
        rider_id=rider.id,
        outlet_id=rider.home_outlet_id,
        kind=K.EARNING.value,
        amount_paise=earning.amount_paise,
        delivery_id=facts.id,
        rate_card_id=card.id,
        straight_m=facts.straight_m,
        breakdown={**earning.breakdown, "rule": earning_rule().name, "finished_at": facts.finished_at.isoformat()},
    )
    session.add(entry)
    rider.earnings_balance_paise += earning.amount_paise
    rider.earned_period_paise += earning.amount_paise
    await session.flush()  # the INSERT, then the rider's UPDATE (version + 1: the event's aggregate_version)
    uow.add_event(
        rider_pay_event(
            rider,
            RIDER_EARNING_RECORDED,
            entry_id=str(entry.id),
            delivery_id=str(facts.id),
            amount_paise=earning.amount_paise,
            outcome=outcome.value,
            rate_card_id=str(card.id),
        )
    )
    failed_unproven = outcome is EarningOutcome.FAILED and not proven
    RIDER_EARNINGS.labels(outcome="failed_unproven" if failed_unproven else outcome.value.lower()).inc()
    RIDER_EARNINGS_PAISE.inc(earning.amount_paise)
    return entry


async def record_earning(uow: UnitOfWork, delivery_id: uuid.UUID) -> RiderEarningEntry | None:
    """
    A finished delivery's EARNING (the consumer's apply step; see the module docstring). None = nothing written: not
    DELIVERED / FAILED or no rider, finished before 9c-2a, already paid, or parked in rider_earnings_pending.
    PERF: 6 statements + the outbox row (facts, card lock, card, rider lock, paid?, INSERT + rider UPDATE).
    """
    session = uow.session
    facts = (await session.execute(FACTS, {"ids": [delivery_id]})).one_or_none()
    if facts is None:
        raise NonRetryableError("delivery not found")  # the event and its row commit together: bad data -> DLQ
    if facts.status not in _PAID or facts.rider_id is None or facts.finished_at is None:
        return None  # DB-state gate: only a finished, ridden delivery pays
    if facts.straight_m is None:
        RIDER_EARNINGS.labels(outcome="legacy").inc()  # finished before 9c-2a measured its facts: never paid here
        return None
    if facts.straight_m > STRAIGHT_MAX_M:
        raise NonRetryableError("drop-off implausibly far from the outlet")
    await lock_rate_cards(session, facts.outlet_id, exclusive=False)  # LOCK 1: the outlet's cards, SHARED
    card = await card_in_force(session, facts.outlet_id, facts.finished_at)
    if card is None:
        await session.execute(
            insert(RiderEarningPending)
            .values(
                delivery_id=facts.id,
                rider_id=facts.rider_id,
                outlet_id=facts.outlet_id,
                finished_at=facts.finished_at,
                reason=PendingReason.NO_RATE_CARD.value,
            )
            .on_conflict_do_nothing(index_elements=["delivery_id"])
        )
        RIDER_EARNINGS.labels(outcome="pending").inc()
        log.warning("delivery.earning_pending", delivery_id=str(delivery_id), outlet_id=str(facts.outlet_id))
        return None
    rider = (await lock_riders(session, [facts.rider_id]))[facts.rider_id]  # LOCK 2: the rider
    return await _write_earning(uow, rider, facts, card)


PENDING_PRICEABLE = text("""
SELECT p.delivery_id, c.id AS card_id
FROM rider_earnings_pending p
CROSS JOIN LATERAL (SELECT k.id FROM rider_rate_cards k
                    WHERE k.outlet_id = p.outlet_id AND k.effective_from <= p.finished_at
                    ORDER BY k.effective_from DESC LIMIT 1) c
WHERE p.outlet_id = :o
ORDER BY p.finished_at, p.delivery_id
LIMIT :n
""").bindparams(bindparam("o", type_=Uuid()))


async def price_pending(uow: UnitOfWork, outlet_id: uuid.UUID, limit: int = PENDING_BATCH_MAX) -> int:
    """
    Price the outlet's waiting deliveries a card now covers (oldest first, at most `limit`), each pending row DELETED
    in the transaction that writes its EARNING. The CALLER holds the outlet's EXCLUSIVE rate-card lock. Idempotent: a
    re-run finds nothing, and an already-paid delivery only loses its stale pending row. Returns the number priced.
    PERF: ix_rider_earnings_pending_outlet + uq_rider_rate_cards_outlet_from; 5 statements + 2 per priced delivery.
    """
    session = uow.session
    rows = (await session.execute(PENDING_PRICEABLE, {"o": outlet_id, "n": min(limit, PENDING_BATCH_MAX)})).all()
    if not rows:
        return 0
    ids = [r.delivery_id for r in rows]
    cards = {
        c.id: c
        for c in (
            await session.scalars(select(RiderRateCard).where(RiderRateCard.id.in_({r.card_id for r in rows})))
        ).all()
    }
    facts = {f.id: f for f in (await session.execute(FACTS, {"ids": ids})).all()}
    riders = await lock_riders(session, sorted({f.rider_id for f in facts.values()}, key=str))  # all at once, id order
    priced = 0
    for r in rows:
        f = facts[r.delivery_id]
        if await _write_earning(uow, riders[f.rider_id], f, cards[r.card_id]) is not None:
            priced += 1
    await session.execute(delete(RiderEarningPending).where(RiderEarningPending.delivery_id.in_(ids)))
    log.info("delivery.earnings_pending_priced", outlet_id=str(outlet_id), priced=priced)
    return priced


# ---------------------------------------------------------------------------------------------- rate cards
async def db_now(session: AsyncSession) -> datetime:
    """The database clock at the transaction's start (one clock for every app instance)."""
    now = await session.scalar(select(func.now()))
    assert now is not None  # noqa: S101 - now() is never NULL
    return now


async def db_clock(session: AsyncSession) -> datetime:
    """The database clock NOW (clock_timestamp(): after a lock wait, not the transaction's start)."""
    now: datetime | None = await session.scalar(select(func.clock_timestamp()))
    assert now is not None  # noqa: S101 - never NULL
    return now


@dataclass(frozen=True, slots=True)
class RateCardRequest:
    base_paise: int
    per_km_paise: int
    included_m: int
    failed_attempt_paise: int
    road_factor_bp: int | None = None  # default: DELIVERY_ETA_ROAD_FACTOR (the same factor the ETA uses)
    effective_from: datetime | None = None  # default: now (DB clock); the past only before the outlet's first card


class RateCards:
    """An outlet's rate cards: publish a new one (audited; never an edit), list them (see module docstring)."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.settings = container.settings
        self.actor = actor
        self.priced_pending = 0  # set by publish(): waiting deliveries the new card priced in its transaction

    async def _snap(self, card_id: uuid.UUID) -> dict[str, Any] | None:
        card = await self.uow.session.get(RiderRateCard, card_id)
        if card is None:
            return None
        return {**asdict(RateTerms.of(card)), "effective_from": card.effective_from.isoformat()}

    @audit_log("rider_pay.rate_card.publish", entity="rider_rate_card", entity_arg=None, snapshot="_snap")
    async def publish(self, *, outlet_id: uuid.UUID, req: RateCardRequest) -> RiderRateCard:
        """
        LOCK: the outlet's rate cards EXCLUSIVE (waits for in-flight pricing; blocks new pricing until COMMIT), then the
        start instant from the clock AFTER the wait. A past start is allowed only before the outlet's earliest card
        (422 otherwise): it can then cover waiting deliveries only. Then the waiting deliveries it covers are priced.
        """
        session = self.uow.session
        await lock_rate_cards(session, outlet_id, exclusive=True)  # LOCK 1
        factor = req.road_factor_bp or round(self.settings.DELIVERY_ETA_ROAD_FACTOR * 10_000)
        now = await db_clock(session)
        start = req.effective_from or now
        if start < now:
            earliest = await session.scalar(
                select(func.min(RiderRateCard.effective_from)).where(RiderRateCard.outlet_id == outlet_id)
            )
            if earliest is not None and start >= earliest:
                raise InvalidInputError(
                    "A rate card starts now or later; the past is allowed only before the outlet's first card "
                    "(deliveries since then were paid by the card in force and keep it)."
                )
        card = RiderRateCard(
            id=uuid7(),
            outlet_id=outlet_id,
            effective_from=start,
            base_paise=req.base_paise,
            per_km_paise=req.per_km_paise,
            included_m=req.included_m,
            failed_attempt_paise=req.failed_attempt_paise,
            road_factor_bp=factor,
            created_by=self.actor.subject_id,
        )
        try:
            async with session.begin_nested():  # a duplicate instant: 409, the request's transaction stays usable
                session.add(card)
                await session.flush()
        except IntegrityError:
            raise RateCardConflictError() from None
        self.priced_pending = await price_pending(self.uow, outlet_id)
        log.info(
            "delivery.rate_card_published",
            outlet_id=str(outlet_id),
            card_id=str(card.id),
            priced_pending=self.priced_pending,
        )
        return card

    async def list(self, outlet_id: uuid.UUID, limit: int) -> tuple[list[RiderRateCard], uuid.UUID | None]:
        """Newest first + the id of the card in force now. PERF: uq_rider_rate_cards_outlet_from."""
        session = self.uow.session
        cards = list(
            (
                await session.scalars(
                    select(RiderRateCard)
                    .where(RiderRateCard.outlet_id == outlet_id)
                    .order_by(RiderRateCard.effective_from.desc())
                    .limit(min(limit, RATE_CARD_LIST_MAX))
                )
            ).all()
        )
        current = await card_in_force(session, outlet_id, await db_now(session))
        return cards, current.id if current else None


# ---------------------------------------------------------------------------------------------- reads
PERIODS = text("""
SELECT
  coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'EARNING' AND l.created_at >= d.day), 0) AS today_paise,
  count(*) FILTER (WHERE l.kind = 'EARNING' AND l.created_at >= d.day) AS today_deliveries,
  coalesce(sum(l.amount_paise) FILTER (WHERE l.kind = 'EARNING'), 0) AS week_paise,
  count(*) FILTER (WHERE l.kind = 'EARNING') AS week_deliveries
FROM (SELECT (date_trunc('day', now() AT TIME ZONE o.timezone) AT TIME ZONE o.timezone) AS day,
             (date_trunc('week', now() AT TIME ZONE o.timezone) AT TIME ZONE o.timezone) AS week
      FROM outlets o WHERE o.id = :o) d
LEFT JOIN rider_earnings_ledger l ON l.rider_id = :r AND l.created_at >= least(d.day, d.week)
""").bindparams(bindparam("r", type_=Uuid()), bindparam("o", type_=Uuid()))


async def earnings_view(session: AsyncSession, settings: Settings, rider: Rider, limit: int) -> dict[str, Any]:
    """
    A rider's earnings: balances, this pay period, today / this week (the home outlet's local calendar, DB clock;
    weeks start Monday) and the newest entries with their breakdown. 2 statements after the rider row.
    PERF: ix_rider_earnings_ledger_rider.
    """
    p = (await session.execute(PERIODS, {"r": rider.id, "o": rider.home_outlet_id})).one()
    entries = (
        await session.scalars(
            select(RiderEarningEntry)
            .where(RiderEarningEntry.rider_id == rider.id)
            .order_by(RiderEarningEntry.created_at.desc(), RiderEarningEntry.id.desc())
            .limit(min(limit, EARNINGS_LIST_MAX))
        )
    ).all()
    return {
        "rider_id": rider.id,
        "earnings_balance_paise": rider.earnings_balance_paise,
        "period": {
            "number": rider.pay_period,
            "earned_paise": rider.earned_period_paise,
            "deducted_paise": rider.deducted_period_paise,
            "deductible_paise": deductible(rider, settings),
        },
        "shortfall_open_paise": rider.shortfall_open_paise,
        "today": {"earned_paise": int(p.today_paise), "deliveries": int(p.today_deliveries)},
        "week": {"earned_paise": int(p.week_paise), "deliveries": int(p.week_deliveries)},
        "entries": list(entries),
    }


async def outlet_rider(session: AsyncSession, outlet_id: uuid.UUID, rider_id: uuid.UUID) -> Rider:
    """A rider of this outlet (another outlet's is "not found": pay belongs to the home outlet)."""
    rider = await session.get(Rider, rider_id)
    if rider is None or rider.home_outlet_id != outlet_id:
        raise NotFoundError("Rider not found")
    return rider
