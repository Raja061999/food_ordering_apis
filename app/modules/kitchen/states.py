"""
PURPOSE:    The KOT lifecycle (State pattern, SPEC 1A item 14): one class per KotStatus with its allowed transitions
            (static_data.kitchen.KOT_TRANSITIONS, the one table) and its entry columns. KotStateMachine is the ONLY
            writer of `kots.status` after creation (an architecture test pins it).
LAYER:      modules / kitchen (domain + persistence)
DEPENDS ON: SQLAlchemy, kitchen.models, kitchen.errors, static_data.kitchen
USED BY:    kitchen.tickets (start / done / void, auto-advance), orders.outlet (staff cancel voids open tickets)

CONCURRENCY:
  - `lock()` takes the ticket FOR UPDATE (PK). Callers that also need the order lock the ORDER FIRST (order ->
    kot, CONCURRENCY.md), so a cancel voiding tickets and a chef finishing one never deadlock.
  - `transition()` is a compare-and-set: UPDATE kots ... WHERE id AND status = <from> AND version = <seen>; zero
    rows (someone changed it, a caller that forgot to lock) -> StaleKotError, never a lost update.
"""

from __future__ import annotations

import uuid
from abc import ABC
from typing import Any, ClassVar

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.common.static_data.kitchen import KOT_TRANSITIONS, KotStatus
from app.core.logging import get_logger
from app.modules.kitchen.errors import InvalidKotTransitionError, StaleKotError
from app.modules.kitchen.models import Kot

log = get_logger()


class KotState(ABC):
    """
    PATTERN:      State.
    WHY:          What a chef or a manager may do with a ticket depends only on its status (a DONE ticket cannot be
                  voided, a VOID one cannot be started). One class per status keeps each rule and its entry columns
                  in one place, with the edges from ONE table the machine enforces on every change.
    HOW TO EXTEND: a new status = a member + its edges in static_data.kitchen + a class here registered in STATES
                  (a unit test checks every status has exactly one class); entry columns go in `on_enter_values`.
    USED BY:      KotStateMachine, kitchen.tickets (guards: is_open)
    """

    status: ClassVar[KotStatus]
    is_open: ClassVar[bool] = False

    @property
    def allowed_transitions(self) -> frozenset[KotStatus]:
        return KOT_TRANSITIONS[self.status]

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        """Extra columns written by the SAME compare-and-set UPDATE that enters this state."""
        return {}


class QueuedState(KotState):
    status = KotStatus.QUEUED
    is_open = True


class InProgressState(KotState):
    status = KotStatus.IN_PROGRESS
    is_open = True

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        return {"started_at": func.now()}


class DoneState(KotState):
    status = KotStatus.DONE

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        return {"done_at": func.now()}


class VoidState(KotState):
    status = KotStatus.VOID

    def on_enter_values(self, reason: str | None) -> dict[str, Any]:
        return {"voided_at": func.now(), "void_reason": reason or "void"}  # CHECK void_data needs both


STATES: dict[KotStatus, KotState] = {s.status: s for s in (QueuedState(), InProgressState(), DoneState(), VoidState())}


def kot_state(kot: Kot) -> KotState:
    return STATES[KotStatus(kot.status)]


class KotStateMachine:
    """Locks tickets and moves them along KOT_TRANSITIONS (see module docstring). The caller owns COMMIT."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, kot_id: uuid.UUID, *, outlet_id: uuid.UUID | None = None) -> Kot | None:
        """SELECT ... FOR UPDATE (PK). `outlet_id` given: another outlet's ticket is None (-> 404)."""
        stmt = select(Kot).where(Kot.id == kot_id)
        if outlet_id is not None:
            stmt = stmt.where(Kot.outlet_id == outlet_id)
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.session.scalars(stmt)).one_or_none()

    async def transition(
        self, kot: Kot, target: KotStatus, *, reason: str | None = None, also_set: dict[str, Any] | None = None
    ) -> None:
        """Compare-and-set on (status, version) + the target's entry columns + `also_set`, one version bump."""
        current = kot_state(kot)
        if target not in current.allowed_transitions:
            raise InvalidKotTransitionError(f"A ticket cannot move from {current.status} to {target}.")
        await self.session.flush()
        seen = kot.version
        values: dict[str, Any] = {
            "status": target.value,
            "version": Kot.version + 1,
            "updated_at": func.now(),
            **STATES[target].on_enter_values(reason),
            **(also_set or {}),
        }
        result = await self.session.execute(
            update(Kot)
            .where(Kot.id == kot.id, Kot.status == current.status.value, Kot.version == seen)
            .values(**values)
            .returning(Kot.version)
            .execution_options(synchronize_session=False)
        )
        new_version = result.scalar_one_or_none()
        if new_version is None:
            raise StaleKotError("The ticket changed meanwhile. Reload it and retry.")
        await self.session.refresh(kot)
        set_committed_value(kot, "version", new_version)
        log.info("kot.transition", kot_id=str(kot.id), from_status=current.status.value, to_status=target.value)
