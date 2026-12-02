"""
PURPOSE:    DeliveryFacade (SPEC 1A item 6): the ONE entry point the delivery routers call; it orchestrates riders,
            dispatch, handover and the dispatcher's commands in ONE unit of work per request, and audits the manager
            and dispatcher writes (@audit_log). Rider actions are not audited (they are the delivery's own record:
            timestamps, offers, events), but every one is checked against the CALLER's rider profile.
LAYER:      modules / delivery (application)
DEPENDS ON: delivery (riders, dispatch, handover, commands, models), audit, rbac (the RIDER role)
USED BY:    delivery.router_rider, delivery.router_admin
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.common.static_data.default_roles import Role
from app.common.static_data.delivery import (
    ACTIVE_DELIVERY,
    RIDER_HOLDING,
    ConfirmReason,
    FailReason,
    KycStatus,
    OfferOutcome,
)
from app.common.static_data.rider_pay import EARNINGS_LIST_MAX, PAYOUT_LIST_MAX
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.delivery import cash, dispatch, earnings, handover, payouts, riders
from app.modules.delivery.commands import DispatchCommand, DispatchCommandService
from app.modules.delivery.errors import DeliveryOtpInvalidError
from app.modules.delivery.live import LocationFanout
from app.modules.delivery.models import Delivery, DeliveryOffer, Rider, RiderLocation, RiderShift
from app.modules.delivery.riders import PositionWrite
from app.modules.kitchen.models import CommandLog
from app.modules.orders.models import Order


class DeliveryFacade:
    """
    PATTERN:      Facade.
    WHY:          A delivery action touches up to five tables, the order's state machine and the outbox in a fixed lock
                  order; the routers must not know that. One method per use case keeps HTTP thin and the rules in
                  one place (and testable without HTTP).
    HOW TO EXTEND: add a method that calls the domain functions; audit manager / dispatcher writes with @audit_log.
    USED BY:      delivery.router_rider, delivery.router_admin
    """

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.settings = container.settings
        self.actor = actor

    # ------------------------------------------------------------------ the rider (own profile only)
    def _fan_out(self, write: PositionWrite) -> None:
        """9b-2: the ping's live frames, built now (rows loaded), published only AFTER the commit (ADR 0042)."""
        fanout = LocationFanout(self.settings, self.container.redis)
        frames = fanout.frames(write)
        if frames and write.rider is not None:
            rider_id = write.rider.id

            async def publish() -> None:
                await fanout.publish(rider_id, frames)

            self.uow.after_commit(publish)

    async def me(self) -> Rider:
        return await riders.rider_of(self.uow.session, self.actor.subject_id)

    async def start_shift(self) -> RiderShift:
        shift = await riders.start_shift(self.uow.session, self.actor.subject_id)
        await self.uow.commit()
        return shift

    async def end_shift(self) -> tuple[RiderShift, int, int]:
        """The ended shift + the cash still in hand and the open shortfall (9c-1: the response warns)."""
        shift, rider = await riders.end_shift(self.uow.session, self.actor.subject_id)
        cash, short = rider.cash_in_hand_paise, rider.shortfall_open_paise
        await self.uow.commit()
        return shift, cash, short

    async def report_position(self, *, lat: float, lng: float, recorded_at: datetime) -> PositionWrite:
        result = await riders.report_position(
            self.uow.session,
            self.actor.subject_id,
            lat=lat,
            lng=lng,
            recorded_at=recorded_at,
            future_s=self.settings.DELIVERY_POSITION_FUTURE_S,
            max_age_h=self.settings.RIDER_LOCATION_MAX_AGE_H,
        )
        self._fan_out(result)
        await self.uow.commit()
        return result

    async def report_fixes(self, fixes: Sequence[riders.Fix]) -> PositionWrite:
        if len(fixes) > self.settings.RIDER_LOCATION_BATCH_MAX:
            raise InvalidInputError(f"At most {self.settings.RIDER_LOCATION_BATCH_MAX} fixes per request.")
        result = await riders.report_fixes(
            self.uow.session,
            self.actor.subject_id,
            fixes,
            future_s=self.settings.DELIVERY_POSITION_FUTURE_S,
            max_age_h=self.settings.RIDER_LOCATION_MAX_AGE_H,
        )
        self._fan_out(result)
        await self.uow.commit()
        return result

    async def track(self, outlet_id: uuid.UUID, delivery_id: uuid.UUID) -> tuple[Delivery, list[Any], bool]:
        """
        The delivery's rider fixes from assignment to its end (or now), oldest first, at most RIDER_TRACK_MAX_POINTS
        (truncated = more exist). PERF: pk_rider_locations (rider_id, recorded_at) per partition; runtime partition
        pruning keeps it to the months the window touches.
        """
        d = await self.delivery(outlet_id, delivery_id)
        if d.rider_id is None or d.assigned_at is None:
            return d, [], False
        limit = self.settings.RIDER_TRACK_MAX_POINTS
        point = func.geometry(RiderLocation.location)
        # an ACTIVE delivery's window is open-ended: a device clock slightly ahead (allowed: DELIVERY_POSITION_FUTURE_S)
        # must not hide the newest fixes; a finished one ends at its finish
        window = [RiderLocation.rider_id == d.rider_id, RiderLocation.recorded_at >= d.assigned_at]
        if d.finished_at is not None:
            window.append(RiderLocation.recorded_at <= d.finished_at)
        rows = await self.uow.session.execute(
            select(RiderLocation.recorded_at, func.ST_Y(point), func.ST_X(point), RiderLocation.speed_kmh)
            .where(*window)
            .order_by(RiderLocation.recorded_at)
            .limit(limit + 1)
        )
        points = list(rows.tuples().all())
        return d, points[:limit], len(points) > limit

    async def my_offers(self) -> list[DeliveryOffer]:
        rider = await self.me()
        rows = await self.uow.session.scalars(  # PERF: uq_delivery_offers_rider_pending (partial)
            select(DeliveryOffer).where(
                DeliveryOffer.rider_id == rider.id, DeliveryOffer.outcome == OfferOutcome.PENDING
            )
        )
        return list(rows.all())

    async def accept(self, offer_id: uuid.UUID) -> Delivery:
        rider = await self.me()
        delivery = await dispatch.accept_offer(self.uow, self.settings, offer_id, rider.id)
        await self.uow.commit()
        return delivery

    async def reject(self, offer_id: uuid.UUID) -> Delivery:
        rider = await self.me()
        delivery = await dispatch.reject_offer(self.uow, offer_id, rider.id)
        await self.uow.commit()
        return delivery

    async def my_deliveries(self) -> list[tuple[Delivery, Order, float | None, float | None]]:
        """The deliveries in hand (ACCEPTED / PICKED_UP) with their orders (the drop-off).
        PERF: ix_deliveries_rider_holding."""
        rider = await self.me()
        point = func.geometry(Order.delivery_location)
        rows = await self.uow.session.execute(
            select(Delivery, Order, func.ST_Y(point), func.ST_X(point))
            .join(Order, Order.id == Delivery.order_id)
            .where(Delivery.rider_id == rider.id, Delivery.status.in_(sorted(RIDER_HOLDING)))
            .order_by(Delivery.assigned_at)
        )
        return [(d, o, lat, lng) for d, o, lat, lng in rows.tuples().all()]

    async def pickup(self, delivery_id: uuid.UUID) -> Delivery:
        rider = await self.me()
        delivery = await handover.pickup(self.uow, self.settings, delivery_id, rider.id, self.actor.subject_id)
        await self.uow.commit()
        return delivery

    async def deliver(self, delivery_id: uuid.UUID, code: str) -> Delivery:
        rider = await self.me()
        try:
            delivery = await handover.deliver(
                self.uow, self.settings, delivery_id, rider.id, self.actor.subject_id, code
            )
        except DeliveryOtpInvalidError:
            await self.uow.commit()  # the wrong try is COUNTED (otp_attempts) even though the request fails
            raise
        await self.uow.commit()
        return delivery

    async def fail(self, delivery_id: uuid.UUID, reason: FailReason, note: str | None) -> Delivery:
        rider = await self.me()
        delivery = await handover.fail(
            self.uow, self.settings, delivery_id, rider.id, self.actor.subject_id, reason, note
        )
        await self.uow.commit()
        return delivery

    # ------------------------------------------------------------------ managers (rider profiles, KYC)
    async def _snap_rider(self, rider_id: uuid.UUID) -> dict[str, Any] | None:
        r = await self.uow.session.get(Rider, rider_id, populate_existing=True)
        if r is None:
            return None
        return {"kyc_status": r.kyc_status, "on_duty": r.on_duty, "max_active": r.max_active, "is_active": r.is_active}

    @audit_log("rider.create", entity="rider", entity_arg=None, snapshot="_snap_rider")
    async def create_rider(
        self, *, admin_user_id: uuid.UUID, home_outlet_id: uuid.UUID, vehicle: str, max_active: int
    ) -> Rider:
        if Role.RIDER.value not in await self._roles_of(admin_user_id):
            raise InvalidInputError("This staff account does not hold the RIDER role.")
        rider = Rider(
            admin_user_id=admin_user_id, home_outlet_id=home_outlet_id, vehicle=vehicle, max_active=max_active
        )
        self.uow.session.add(rider)
        try:
            await self.uow.session.flush()
        except IntegrityError as exc:
            if "uq_riders_admin_user" in str(exc.orig):
                raise ConflictError("This staff account already has a rider profile.") from None
            raise NotFoundError("Staff account or outlet not found") from None  # a foreign key
        await self.uow.session.refresh(rider)
        return rider

    async def _roles_of(self, admin_user_id: uuid.UUID) -> set[str]:
        from app.modules.rbac.models import Role as RoleRow  # noqa: PLC0415
        from app.modules.rbac.models import UserRole  # noqa: PLC0415

        rows = await self.uow.session.scalars(
            select(RoleRow.name)
            .join(UserRole, UserRole.role_id == RoleRow.id)
            .where(UserRole.admin_user_id == admin_user_id)
        )
        return set(rows.all())

    @audit_log("rider.kyc", entity="rider", entity_arg="rider_id", snapshot="_snap_rider")
    async def set_kyc(self, *, rider_id: uuid.UUID, status: KycStatus) -> Rider:
        return await riders.set_kyc(self.uow.session, rider_id, status)

    async def riders_of(self, outlet_ids: Sequence[uuid.UUID] | None) -> list[Rider]:
        """Riders of these outlets (None = all, head office). PERF: ix_riders_home_outlet."""
        stmt = select(Rider).order_by(Rider.home_outlet_id, Rider.id)
        if outlet_ids is not None:
            stmt = stmt.where(Rider.home_outlet_id.in_(list(outlet_ids)))
        return list((await self.uow.session.scalars(stmt)).all())

    # ------------------------------------------------------------------ dispatchers (an outlet's deliveries)
    async def board(self, outlet_id: uuid.UUID, *, limit: int) -> list[Delivery]:
        """The outlet's ACTIVE deliveries, newest first. PERF: ix_deliveries_outlet_active (partial)."""
        rows = await self.uow.session.scalars(
            select(Delivery)
            .where(Delivery.outlet_id == outlet_id, Delivery.status.in_(sorted(ACTIVE_DELIVERY)))
            .order_by(Delivery.created_at.desc())
            .limit(limit)
        )
        return list(rows.all())

    async def delivery(self, outlet_id: uuid.UUID, delivery_id: uuid.UUID) -> Delivery:
        d = await self.uow.session.get(Delivery, delivery_id)
        if d is None or d.outlet_id != outlet_id:
            raise NotFoundError("Delivery not found")
        return d

    async def run_command(self, outlet_id: uuid.UUID, command: DispatchCommand) -> CommandLog:
        return await DispatchCommandService(self.uow, self.container, self.actor).run(
            delivery_id=command.delivery_id, outlet_id=outlet_id, command=command
        )

    async def undo_command(self, outlet_id: uuid.UUID, command_id: uuid.UUID) -> CommandLog:
        return await DispatchCommandService(self.uow, self.container, self.actor).undo(
            command_id=command_id, outlet_id=outlet_id
        )

    async def _snap_delivery(self, delivery_id: uuid.UUID) -> dict[str, Any] | None:
        d = await self.uow.session.get(Delivery, delivery_id, populate_existing=True)
        return None if d is None else {"status": d.status, "rider_id": d.rider_id, "attempt": d.attempt}

    @audit_log("delivery.confirm", entity="delivery", entity_arg="delivery_id", snapshot="_snap_delivery")
    async def confirm_delivered(
        self, *, delivery_id: uuid.UUID, outlet_id: uuid.UUID, note: str, reason: ConfirmReason
    ) -> Delivery:
        return await handover.confirm_delivered(
            self.uow, self.settings, delivery_id, outlet_id, self.actor.subject_id, note, reason
        )

    # ------------------------------------------------------------------ 9c-1: the rider's own cash
    async def my_cash(self) -> dict[str, Any]:
        return await cash.my_cash(self.uow.session, await self.me())

    async def my_earnings(self) -> dict[str, Any]:
        """9c-2a: GET /rider/earnings (the caller's own; no rider id in the path)."""
        return await earnings.earnings_view(self.uow.session, self.settings, await self.me(), EARNINGS_LIST_MAX)

    async def my_payouts(self) -> dict[str, Any]:
        """9c-2b-1: GET /rider/payouts (the caller's own; no rider id in the path)."""
        return await payouts.my_payouts(self.uow.session, self.settings, await self.me(), PAYOUT_LIST_MAX)

    @audit_log("delivery.reattempt", entity="delivery", entity_arg=None, snapshot="_snap_delivery")
    async def reattempt(self, *, order_id: uuid.UUID, outlet_id: uuid.UUID) -> Delivery:
        return await handover.reattempt(self.uow, self.settings, order_id, outlet_id)
