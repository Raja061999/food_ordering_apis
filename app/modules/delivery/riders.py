"""
PURPOSE:    Riders (9a, ADR 0040): profiles and KYC status (managers), shifts and the latest position (the rider), and
            the capacity slot every assignment takes and every finish gives back.
LAYER:      modules / delivery (domain + persistence)
DEPENDS ON: delivery (models, errors, events), algorithms.geohash, admin_users / rbac (the RIDER role)
USED BY:    delivery.dispatch (accept), delivery.handover (finish), delivery.commands (assign / reassign / revoke),
            delivery routers

CONCURRENCY: the rider row is the LAST lock of any path (order -> delivery -> offer -> rider). `take_slot` /
`free_slot` change active_count under it; the CHECK active_count <= max_active is the backstop. Two riders in one
transaction (a reassign) are locked in id order.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ARRAY, DateTime, Float, SmallInteger, Uuid, bindparam, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.geohash import encode
from app.common.static_data.delivery import RIDER_HOLDING, KycStatus
from app.core.exceptions import InvalidInputError, NotFoundError
from app.core.logging import get_logger
from app.core.metrics import RIDER_LOCATION_FIXES
from app.modules.delivery.errors import (
    RiderAlreadyOnDutyError,
    RiderAtCapacityError,
    RiderHasDeliveriesError,
    RiderKycNotVerifiedError,
    RiderNotOnDutyError,
    RiderProfileRequiredError,
)
from app.modules.delivery.models import Rider, RiderPosition, RiderShift

log = get_logger()


async def rider_of(session: AsyncSession, admin_user_id: uuid.UUID, *, lock: bool = False) -> Rider:
    """The caller's rider profile (403 RIDER_PROFILE_REQUIRED without one). PERF: uq_riders_admin_user."""
    stmt = select(Rider).where(Rider.admin_user_id == admin_user_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    rider: Rider | None = await session.scalar(stmt)
    if rider is None or not rider.is_active:
        raise RiderProfileRequiredError()
    return rider


async def lock_riders(session: AsyncSession, rider_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Rider]:
    """Rider rows FOR UPDATE in id order (LAST in every lock order)."""
    ids = sorted(set(rider_ids), key=str)
    rows = await session.scalars(
        select(Rider)
        .where(Rider.id.in_(ids))
        .order_by(Rider.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {r.id: r for r in rows.all()}


def check_assignable(rider: Rider | None, outlet_id: uuid.UUID) -> Rider:
    """A rider a delivery of `outlet_id` may go to NOW: the outlet's own, active, on duty, with a free slot."""
    if rider is None or rider.home_outlet_id != outlet_id or not rider.is_active:
        raise NotFoundError("Rider not found")
    if not rider.on_duty:
        raise RiderNotOnDutyError()
    if rider.active_count >= rider.max_active:
        raise RiderAtCapacityError()
    return rider


def take_slot(rider: Rider) -> None:
    """One more delivery in hand (rider row locked by the caller; check_assignable ran)."""
    rider.active_count += 1


def free_slot(rider: Rider) -> None:
    """One delivery fewer (rider row locked by the caller). Never below zero (the CHECK backs it)."""
    rider.active_count = max(0, rider.active_count - 1)


# ---------------------------------------------------------------------------------------------- shifts
async def start_shift(session: AsyncSession, admin_user_id: uuid.UUID) -> RiderShift:
    rider = await rider_of(session, admin_user_id, lock=True)  # LOCK: the rider row
    if rider.kyc_status != KycStatus.VERIFIED:
        raise RiderKycNotVerifiedError()
    if rider.on_duty:
        raise RiderAlreadyOnDutyError()
    shift = RiderShift(rider_id=rider.id)
    session.add(shift)
    rider.on_duty = True
    await session.flush()  # uq_rider_shifts_open backs the on_duty check
    await session.refresh(shift)
    log.info("delivery.shift_started", rider_id=str(rider.id))
    return shift


async def end_shift(session: AsyncSession, admin_user_id: uuid.UUID) -> tuple[RiderShift, Rider]:
    """Off duty: only with no delivery in hand; a pending offer is withdrawn (its delivery goes back to the queue).
    9c-1: allowed while holding COD cash (a phone that died must not trap a rider on duty); the caller warns."""
    rider = await rider_of(session, admin_user_id)
    from app.modules.delivery.dispatch import withdraw_offers_of  # noqa: PLC0415 - dispatch imports riders

    await withdraw_offers_of(session, rider.id)  # LOCK: delivery -> offer (before the rider row: the lock order)
    rider = await rider_of(session, admin_user_id, lock=True)  # LOCK: the rider row (last)
    if not rider.on_duty:
        raise RiderNotOnDutyError()
    if rider.active_count:
        raise RiderHasDeliveriesError()
    shift = await session.scalar(
        select(RiderShift).where(RiderShift.rider_id == rider.id, RiderShift.ended_at.is_(None)).with_for_update()
    )
    if shift is None:  # on_duty without a shift row cannot happen (start writes both); repair rather than fail
        shift = RiderShift(rider_id=rider.id)
        session.add(shift)
    shift.ended_at = func.now()
    rider.on_duty = False
    await session.flush()
    await session.refresh(shift)
    log.info("delivery.shift_ended", rider_id=str(rider.id))
    return shift, rider


# ---------------------------------------------------------------------------------------------- position
@dataclass(frozen=True, slots=True)
class Fix:
    """One GPS fix from the rider's device."""

    lat: float
    lng: float
    recorded_at: datetime
    accuracy_m: int | None = None
    speed_kmh: int | None = None


@dataclass(frozen=True, slots=True)
class HeldDelivery:
    """9b-2: a delivery the rider holds (ACCEPTED / PICKED_UP), with what its customer's live view needs."""

    delivery_id: uuid.UUID
    order_id: uuid.UUID
    status: str
    outlet: tuple[float, float]  # (lat, lng)
    drop_off: tuple[float, float] | None  # (lat, lng); PII: never logged


@dataclass(frozen=True, slots=True)
class PositionWrite:
    applied: bool  # the newest fix moved the latest position (False: older than the stored one: ignored, not an error)
    recorded_at: datetime  # the newest fix's time
    stored: int = 0  # new fixes in the history
    duplicates: int = 0  # (rider, device time) already stored: a retried batch
    too_old: int = 0  # older than RIDER_LOCATION_MAX_AGE_H: skipped
    # 9b-2, for the live fan-out after commit (delivery.live): who moved, where to, and what they carry
    rider: Rider | None = None
    newest: Fix | None = None
    held: tuple[HeldDelivery, ...] = ()


# The clock check + (9b-2) the deliveries the rider holds, in ONE statement: one row with the clock verdict, plus one
# per held delivery (LEFT JOIN). PERF: ix_deliveries_rider_holding (the predicate below is the index's).
_HOLDING_IN = ", ".join(f"'{s.value}'" for s in sorted(RIDER_HOLDING))
_CONTEXT = text(
    "SELECT (:t > now() + make_interval(secs => :s)) AS too_far, d.id AS delivery_id, d.order_id, d.status,"
    " ST_Y(ol.location::geometry) AS outlet_lat, ST_X(ol.location::geometry) AS outlet_lng,"
    " ST_Y(o.delivery_location::geometry) AS drop_lat, ST_X(o.delivery_location::geometry) AS drop_lng"
    " FROM (SELECT 1) AS one"
    " LEFT JOIN deliveries d ON d.rider_id = :rider AND d.status IN ('ACCEPTED', 'PICKED_UP')"
    " LEFT JOIN outlets ol ON ol.id = d.outlet_id"
    " LEFT JOIN orders o ON o.id = d.order_id"
).bindparams(bindparam("rider", type_=Uuid()), bindparam("t", type_=DateTime(timezone=True)))
assert {s.value for s in RIDER_HOLDING} == {"ACCEPTED", "PICKED_UP"}, "keep _CONTEXT's IN list = RIDER_HOLDING"  # noqa: S101


# The history (9b-1): ONE statement for the whole batch. Fixes older than the max age are skipped (they would also
# fall outside the kept partitions); a repeated device time is the same fix (PK; ON CONFLICT DO NOTHING).
_HISTORY = text("""
WITH f AS (
    SELECT * FROM unnest(:ts, :lat, :lng, :acc, :spd) AS f(recorded_at, lat, lng, accuracy_m, speed_kmh)
), fresh AS (
    SELECT * FROM f WHERE recorded_at >= now() - make_interval(hours => :max_age)
), ins AS (
    INSERT INTO rider_locations (rider_id, recorded_at, location, accuracy_m, speed_kmh)
    SELECT :rider, recorded_at, ST_SetSRID(ST_MakePoint(lng, lat), 4326)::geography, accuracy_m, speed_kmh FROM fresh
    ON CONFLICT (rider_id, recorded_at) DO NOTHING
    RETURNING 1
)
SELECT (SELECT count(*) FROM f) AS total, (SELECT count(*) FROM fresh) AS fresh, (SELECT count(*) FROM ins) AS stored
""").bindparams(
    bindparam("rider", type_=Uuid()),
    bindparam("ts", type_=ARRAY(DateTime(timezone=True))),
    bindparam("lat", type_=ARRAY(Float())),
    bindparam("lng", type_=ARRAY(Float())),
    bindparam("acc", type_=ARRAY(SmallInteger())),
    bindparam("spd", type_=ARRAY(SmallInteger())),
)


async def report_fixes(
    session: AsyncSession, admin_user_id: uuid.UUID, fixes: Sequence[Fix], *, future_s: int, max_age_h: int
) -> PositionWrite:
    """
    A batch of the rider's GPS fixes (9b-1): the history gets every fresh, new one (ONE statement); the LATEST
    position (rider_positions) gets the newest, where the newest device timestamp wins (a delayed, out-of-order
    batch never moves the rider back). A fix stamped too far in the future (a broken device clock) refuses the batch.
    Statements: profile, the clock check (+ the held deliveries, 9b-2), the history, the latest-position upsert.
    """
    rider = await rider_of(session, admin_user_id)
    newest = max(fixes, key=lambda f: f.recorded_at)
    context = (
        await session.execute(_CONTEXT, {"t": newest.recorded_at, "s": float(future_s), "rider": rider.id})
    ).all()
    if context[0].too_far:
        raise InvalidInputError("recorded_at is in the future; check the device clock.")
    held = tuple(
        HeldDelivery(
            row.delivery_id,
            row.order_id,
            row.status,
            (row.outlet_lat, row.outlet_lng),
            None if row.drop_lat is None else (row.drop_lat, row.drop_lng),
        )
        for row in context
        if row.delivery_id is not None
    )
    counts = (
        await session.execute(
            _HISTORY,
            {
                "rider": rider.id,
                "ts": [f.recorded_at for f in fixes],
                "lat": [f.lat for f in fixes],
                "lng": [f.lng for f in fixes],
                "acc": [f.accuracy_m for f in fixes],
                "spd": [f.speed_kmh for f in fixes],
                "max_age": max_age_h,
            },
        )
    ).one()
    too_old, duplicates = counts.total - counts.fresh, counts.fresh - counts.stored
    RIDER_LOCATION_FIXES.labels(outcome="stored").inc(counts.stored)
    RIDER_LOCATION_FIXES.labels(outcome="duplicate").inc(duplicates)
    RIDER_LOCATION_FIXES.labels(outcome="too_old").inc(too_old)
    point = f"SRID=4326;POINT({newest.lng} {newest.lat})"
    stmt = insert(RiderPosition).values(
        rider_id=rider.id, location=point, geohash=encode(newest.lat, newest.lng, 12), recorded_at=newest.recorded_at
    )
    upsert = stmt.on_conflict_do_update(
        index_elements=[RiderPosition.rider_id],
        set_={
            "location": stmt.excluded.location,
            "geohash": stmt.excluded.geohash,
            "recorded_at": stmt.excluded.recorded_at,
            "updated_at": func.now(),
        },
        where=RiderPosition.recorded_at < stmt.excluded.recorded_at,
    ).returning(RiderPosition.recorded_at)
    applied = (await session.execute(upsert)).scalar_one_or_none()
    return PositionWrite(
        applied is not None,
        newest.recorded_at,
        counts.stored,
        duplicates,
        too_old,
        rider=rider,
        newest=newest,
        held=held,
    )


async def report_position(
    session: AsyncSession,
    admin_user_id: uuid.UUID,
    *,
    lat: float,
    lng: float,
    recorded_at: datetime,
    future_s: int,
    max_age_h: int = 24,
) -> PositionWrite:
    """One fix (9a's PUT /rider/position): a batch of one, so it also lands in the history."""
    return await report_fixes(
        session, admin_user_id, [Fix(lat, lng, recorded_at)], future_s=future_s, max_age_h=max_age_h
    )


# ---------------------------------------------------------------------------------------------- managers
async def set_kyc(session: AsyncSession, rider_id: uuid.UUID, status: KycStatus) -> Rider:
    """
    A manager's KYC decision. Anything but VERIFIED takes an on-duty rider off duty, and only when nothing is in hand
    (409 RIDER_HAS_DELIVERIES: reassign first); a pending offer is withdrawn (its delivery goes back to the queue).
    """
    from app.modules.delivery.dispatch import withdraw_offers_of  # noqa: PLC0415 - dispatch imports riders

    if status != KycStatus.VERIFIED:
        await withdraw_offers_of(session, rider_id)  # LOCK: delivery -> offer, before the rider row
    rider = (await lock_riders(session, [rider_id])).get(rider_id)  # LOCK: the rider row (last)
    if rider is None:
        raise NotFoundError("Rider not found")
    if status != KycStatus.VERIFIED and rider.on_duty:
        if rider.active_count:
            raise RiderHasDeliveriesError()
        rider.on_duty = False
        await session.execute(
            update(RiderShift)
            .where(RiderShift.rider_id == rider.id, RiderShift.ended_at.is_(None))
            .values(ended_at=func.now())
        )
    rider.kyc_status = status.value
    await session.flush()
    await session.refresh(rider)
    return rider
