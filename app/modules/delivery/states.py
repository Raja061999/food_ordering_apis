"""
PURPOSE:    The delivery lifecycle (State pattern, SPEC 1A item 14: "Delivery"): one class per DeliveryStatus with
            its allowed transitions (static_data.delivery.DELIVERY_TRANSITIONS, the one table) and its entry columns.
            DeliveryStateMachine is the ONLY writer of `deliveries.status` after creation.
LAYER:      modules / delivery (domain + persistence)
DEPENDS ON: SQLAlchemy, delivery.models, delivery.errors, static_data.delivery
USED BY:    delivery.dispatch (offer / expire), delivery.service (accept / pickup / deliver / fail / cancel),
            delivery.commands (assign / reassign / revoke)

CONCURRENCY (LOCK ORDER, CONCURRENCY.md): order row -> delivery row -> offer row -> rider row. `lock()` takes the
delivery FOR UPDATE; a caller that also needs the order locks the ORDER FIRST (pickup / deliver / fail / cancel);
the rider row (capacity) is always last. `transition()` is a compare-and-set on (status, version): zero rows ->
StaleDeliveryError, never a lost update.
"""

from __future__ import annotations

import uuid
from abc import ABC
from typing import Any, ClassVar

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.common.static_data.delivery import DELIVERY_TRANSITIONS, DeliveryStatus
from app.core.logging import get_logger
from app.modules.delivery.errors import InvalidDeliveryTransitionError, StaleDeliveryError
from app.modules.delivery.models import Delivery

log = get_logger()


class DeliveryState(ABC):
    """
    PATTERN:      State.
    WHY:          What a rider, a dispatcher or the dispatch loop may do with a delivery depends only on its status
                  (only an ACCEPTED one can be picked up; a PICKED_UP one can no longer be cancelled or reassigned).
                  One class per status keeps each rule and its entry columns in one place; the edges come from ONE
                  table the machine enforces on every change.
    HOW TO EXTEND: a new status = a member + its edges in static_data.delivery + a class here registered in STATES (a
                  unit test checks every status has exactly one class); entry columns go in `on_enter_values`.
    USED BY:      DeliveryStateMachine, delivery.service / dispatch / commands (guards: holds_rider, is_active)
    """

    status: ClassVar[DeliveryStatus]
    holds_rider: ClassVar[bool] = False  # counts against the rider's capacity
    is_active: ClassVar[bool] = True

    @property
    def allowed_transitions(self) -> frozenset[DeliveryStatus]:
        return DELIVERY_TRANSITIONS[self.status]

    def on_enter_values(self) -> dict[str, Any]:
        """Extra columns written by the SAME compare-and-set UPDATE that enters this state."""
        return {}


class UnassignedState(DeliveryState):
    status = DeliveryStatus.UNASSIGNED

    def on_enter_values(self) -> dict[str, Any]:
        return {"rider_id": None, "assigned_at": None}


class OfferedState(DeliveryState):
    status = DeliveryStatus.OFFERED


class AcceptedState(DeliveryState):
    status = DeliveryStatus.ACCEPTED
    holds_rider = True

    def on_enter_values(self) -> dict[str, Any]:
        return {"assigned_at": func.now()}


class PickedUpState(DeliveryState):
    status = DeliveryStatus.PICKED_UP
    holds_rider = True

    def on_enter_values(self) -> dict[str, Any]:
        return {"picked_up_at": func.now()}


class _Finished(DeliveryState):
    is_active = False

    def on_enter_values(self) -> dict[str, Any]:
        return {"finished_at": func.now()}


class DeliveredState(_Finished):
    status = DeliveryStatus.DELIVERED


class FailedState(_Finished):
    status = DeliveryStatus.FAILED


class CancelledState(_Finished):
    status = DeliveryStatus.CANCELLED


STATES: dict[DeliveryStatus, DeliveryState] = {
    s.status: s
    for s in (
        UnassignedState(),
        OfferedState(),
        AcceptedState(),
        PickedUpState(),
        DeliveredState(),
        FailedState(),
        CancelledState(),
    )
}


def delivery_state(delivery: Delivery) -> DeliveryState:
    return STATES[DeliveryStatus(delivery.status)]


class DeliveryStateMachine:
    """Locks deliveries and moves them along DELIVERY_TRANSITIONS. The caller owns COMMIT."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, delivery_id: uuid.UUID, *, outlet_id: uuid.UUID | None = None) -> Delivery | None:
        """The delivery FOR UPDATE (PK). `outlet_id` given: another outlet's delivery is None (-> 404)."""
        stmt = select(Delivery).where(Delivery.id == delivery_id)
        if outlet_id is not None:
            stmt = stmt.where(Delivery.outlet_id == outlet_id)
        delivery: Delivery | None = await self.session.scalar(
            stmt.with_for_update().execution_options(populate_existing=True)
        )
        return delivery

    async def transition(
        self, delivery: Delivery, target: DeliveryStatus, *, also_set: dict[str, Any] | None = None
    ) -> None:
        """Move `delivery` to `target` (CAS on status + version), with the target's entry values and `also_set`."""
        current = delivery_state(delivery)
        if target not in current.allowed_transitions:
            raise InvalidDeliveryTransitionError(f"A delivery cannot move from {current.status} to {target}.")
        await self.session.flush()
        seen = delivery.version
        result = await self.session.execute(
            update(Delivery)
            .where(Delivery.id == delivery.id, Delivery.status == current.status.value, Delivery.version == seen)
            .values(
                status=target.value,
                version=Delivery.version + 1,
                updated_at=func.now(),
                **STATES[target].on_enter_values(),
                **(also_set or {}),
            )
            .returning(Delivery.version)
            .execution_options(synchronize_session=False)
        )
        new_version = result.scalar_one_or_none()
        if new_version is None:
            raise StaleDeliveryError("The delivery changed meanwhile. Reload it and retry.")
        await self.session.refresh(delivery)
        set_committed_value(delivery, "version", new_version)
        log.info("delivery.transition", delivery_id=str(delivery.id), from_status=current.status, to_status=target)
