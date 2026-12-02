"""
PURPOSE:    Undoable dispatcher commands (SPEC 1A item 13: AssignRider / ReassignRider, + RevokeRider), each recorded
            in command_log (who, what, before / after rider) and audited; an undo is a new command_log row pointing at
            the command it reverted (the 7a kitchen pattern, target = a delivery).
LAYER:      modules / delivery (application)
DEPENDS ON: delivery (states, riders, dispatch.withdraw_pending, events, errors), kitchen.models.CommandLog, audit
USED BY:    delivery.router_admin (assign / reassign / revoke / undo)

RULES:
  - assign: an UNASSIGNED or OFFERED delivery (a pending offer is withdrawn) -> ACCEPTED by the chosen rider (the
    outlet's own, on duty, with a free slot);
  - reassign: an ACCEPTED delivery changes rider (old slot back, new slot taken); revoke: ACCEPTED -> UNASSIGNED;
  - nothing once the food is picked up (PICKED_UP): the rider holding it finishes it, or fails it;
  - undo only while the delivery still shows what the command did, and only once (uq_command_log_undoes);
  - 9c-1: a COD delivery respects the new rider's cash limit (409 RIDER_CASH_LIMIT) unless the dispatcher holds
    dispatch:override_cash_limit and gives a reason (recorded in params: the audit row carries it); an undo never
    overrides.
LOCK ORDER: command_log row (undo) -> delivery -> offer -> riders (id order). Never the order row: a rider change does
not move the order.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.common.static_data.commands import CommandKind
from app.common.static_data.delivery import DELIVERY_ASSIGNED, DELIVERY_UNASSIGNED, DeliveryStatus
from app.core.config import Settings
from app.core.container import AppContainer
from app.core.exceptions import AppError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.delivery.cash import check_cash_limit
from app.modules.delivery.dispatch import withdraw_pending
from app.modules.delivery.errors import InvalidDeliveryTransitionError, RiderCashLimitError
from app.modules.delivery.events import delivery_event
from app.modules.delivery.models import Delivery
from app.modules.delivery.riders import check_assignable, free_slot, lock_riders, take_slot
from app.modules.delivery.states import DeliveryStateMachine
from app.modules.kitchen.errors import CommandNotUndoableError
from app.modules.kitchen.models import CommandLog

TARGET = "delivery"
ASSIGNABLE: frozenset[DeliveryStatus] = frozenset({DeliveryStatus.UNASSIGNED, DeliveryStatus.OFFERED})


@dataclass(frozen=True, slots=True)
class CommandContext:
    uow: UnitOfWork
    outlet_id: uuid.UUID
    actor_id: uuid.UUID
    settings: Settings
    # 9c-1: let a COD delivery past the rider's cash limit (the router checked dispatch:override_cash_limit and
    # took a reason; the reason is in the command_log params and the audit row). Never on an undo.
    cash_override: bool = False


class DispatchCommand(ABC):
    """
    PATTERN:      Command.
    WHY:          "Give order 42 to Ravi" is an object: logged with exactly what it changed, audited, listed, and UNDONE
                  later from that record, without the router knowing how (the same shape as the kitchen's AssignChef).
    HOW TO EXTEND: subclass with a `kind` (a CommandKind member), implement execute() -> params (the before / after
                  rider undo needs) and undo(); register it in COMMANDS.
    USED BY:      DispatchCommandService (the invoker: runs, logs, audits)
    """

    kind: ClassVar[CommandKind]

    def __init__(
        self, delivery_id: uuid.UUID, rider_id: uuid.UUID | None = None, *, cash_override_reason: str | None = None
    ) -> None:
        self.delivery_id = delivery_id
        self.rider_id = rider_id
        self.cash_override_reason = cash_override_reason

    @classmethod
    def from_log(cls, delivery_id: uuid.UUID, params: dict[str, Any]) -> DispatchCommand:
        after = params.get("after_rider_id")
        return cls(delivery_id, uuid.UUID(after) if after else None)

    @abstractmethod
    async def execute(self, ctx: CommandContext) -> dict[str, Any]: ...

    @abstractmethod
    async def undo(self, ctx: CommandContext, params: dict[str, Any]) -> dict[str, Any]: ...


async def _locked(ctx: CommandContext, delivery_id: uuid.UUID) -> Delivery:
    delivery = await DeliveryStateMachine(ctx.uow.session).lock(delivery_id, outlet_id=ctx.outlet_id)  # LOCK
    if delivery is None:
        raise NotFoundError("Delivery not found")
    return delivery


async def _assign(ctx: CommandContext, delivery: Delivery, rider_id: uuid.UUID, *, undo: bool = False) -> None:
    """UNASSIGNED / OFFERED -> ACCEPTED by `rider_id` (pending offer withdrawn, a slot taken)."""
    if delivery.status not in ASSIGNABLE:
        if undo:
            raise CommandNotUndoableError(f"The delivery is {delivery.status} now; it can no longer be undone.")
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery cannot be assigned; reassign it instead.")
    withdrawn = await withdraw_pending(ctx.uow.session, delivery)  # LOCK: the offer
    rider = (await lock_riders(ctx.uow.session, [rider_id])).get(rider_id)  # LOCK: the rider, last
    try:
        check_assignable(rider, ctx.outlet_id)
    except AppError:
        if undo:
            raise CommandNotUndoableError("The previous rider is not available any more.") from None
        raise
    assert rider is not None  # noqa: S101
    try:  # 9c-1: the cash limit, under the rider lock (an undo never overrides it)
        await check_cash_limit(
            ctx.uow.session, ctx.settings, rider, delivery.cod_due_paise, at="assign", override=ctx.cash_override
        )
    except RiderCashLimitError:
        if undo:
            raise CommandNotUndoableError("The previous rider is at the cash limit now.") from None
        raise
    take_slot(rider)
    await DeliveryStateMachine(ctx.uow.session).transition(
        delivery, DeliveryStatus.ACCEPTED, also_set={"rider_id": rider_id}
    )
    extra = {"withdrawn_rider_id": str(withdrawn)} if withdrawn and withdrawn != rider_id else {}
    ctx.uow.add_event(delivery_event(delivery, DELIVERY_ASSIGNED, by="dispatcher", **extra))


async def _revoke(ctx: CommandContext, delivery: Delivery) -> uuid.UUID:
    """ACCEPTED -> UNASSIGNED (the rider's slot back). Returns the rider it had."""
    if delivery.status != DeliveryStatus.ACCEPTED or delivery.rider_id is None:
        raise InvalidDeliveryTransitionError(f"A {delivery.status} delivery has no rider to take away.")
    before = delivery.rider_id
    free_slot((await lock_riders(ctx.uow.session, [before]))[before])  # LOCK: the rider
    await DeliveryStateMachine(ctx.uow.session).transition(delivery, DeliveryStatus.UNASSIGNED)
    ctx.uow.add_event(delivery_event(delivery, DELIVERY_UNASSIGNED, previous_rider_id=str(before)))
    return before


def _override(command: DispatchCommand) -> dict[str, Any]:
    """9c-1: the cash-limit override reason, recorded in the command's params (and so in its audit row)."""
    return {"cash_limit_override_reason": command.cash_override_reason} if command.cash_override_reason else {}


def _shows(delivery: Delivery, rider_id: str | None) -> bool:
    return (str(delivery.rider_id) if delivery.rider_id else None) == rider_id


class AssignRider(DispatchCommand):
    kind = CommandKind.ASSIGN_RIDER

    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        assert self.rider_id is not None  # noqa: S101 - the router builds it with a rider
        delivery = await _locked(ctx, self.delivery_id)
        await _assign(ctx, delivery, self.rider_id)
        return {
            "delivery_id": str(delivery.id),
            "before_rider_id": None,
            "after_rider_id": str(self.rider_id),
            **_override(self),
        }

    async def undo(self, ctx: CommandContext, params: dict[str, Any]) -> dict[str, Any]:
        delivery = await _locked(ctx, self.delivery_id)
        if delivery.status != DeliveryStatus.ACCEPTED or not _shows(delivery, params["after_rider_id"]):
            raise CommandNotUndoableError("The delivery changed since; this command can no longer be undone.")
        before = await _revoke(ctx, delivery)
        return {"delivery_id": str(delivery.id), "before_rider_id": str(before), "after_rider_id": None}


class ReassignRider(DispatchCommand):
    kind = CommandKind.REASSIGN_RIDER

    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        assert self.rider_id is not None  # noqa: S101
        delivery = await _locked(ctx, self.delivery_id)
        before = await _swap(ctx, delivery, self.rider_id)
        return {
            "delivery_id": str(delivery.id),
            "before_rider_id": str(before),
            "after_rider_id": str(self.rider_id),
            **_override(self),
        }

    async def undo(self, ctx: CommandContext, params: dict[str, Any]) -> dict[str, Any]:
        delivery = await _locked(ctx, self.delivery_id)
        if delivery.status != DeliveryStatus.ACCEPTED or not _shows(delivery, params["after_rider_id"]):
            raise CommandNotUndoableError("The delivery changed since; this command can no longer be undone.")
        back = uuid.UUID(params["before_rider_id"])
        try:
            before = await _swap(ctx, delivery, back)
        except AppError:
            raise CommandNotUndoableError("The previous rider is not available any more.") from None
        return {"delivery_id": str(delivery.id), "before_rider_id": str(before), "after_rider_id": str(back)}


async def _swap(ctx: CommandContext, delivery: Delivery, to: uuid.UUID) -> uuid.UUID:
    """An ACCEPTED delivery's rider -> `to` (both rider rows locked in id order; old slot back, new slot taken)."""
    if delivery.status != DeliveryStatus.ACCEPTED or delivery.rider_id is None:
        raise InvalidDeliveryTransitionError(f"Only an accepted delivery can be reassigned (it is {delivery.status}).")
    before = delivery.rider_id
    if before == to:
        raise InvalidDeliveryTransitionError("The delivery is already with this rider.")
    riders = await lock_riders(ctx.uow.session, [before, to])  # LOCK: both riders, id order
    target = check_assignable(riders.get(to), ctx.outlet_id)
    await check_cash_limit(  # 9c-1: the new rider's exposure (this delivery is not theirs yet: not double-counted)
        ctx.uow.session, ctx.settings, target, delivery.cod_due_paise, at="assign", override=ctx.cash_override
    )
    free_slot(riders[before])
    take_slot(target)
    delivery.rider_id = to
    delivery.assigned_at = func.now()
    await ctx.uow.session.flush()  # ORM version CAS under the delivery row lock
    await ctx.uow.session.refresh(delivery)
    ctx.uow.add_event(delivery_event(delivery, DELIVERY_ASSIGNED, by="dispatcher", previous_rider_id=str(before)))
    return before


class RevokeRider(DispatchCommand):
    kind = CommandKind.REVOKE_RIDER

    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        delivery = await _locked(ctx, self.delivery_id)
        before = await _revoke(ctx, delivery)
        return {"delivery_id": str(delivery.id), "before_rider_id": str(before), "after_rider_id": None}

    async def undo(self, ctx: CommandContext, params: dict[str, Any]) -> dict[str, Any]:
        delivery = await _locked(ctx, self.delivery_id)
        back = uuid.UUID(params["before_rider_id"])
        await _assign(ctx, delivery, back, undo=True)
        return {"delivery_id": str(delivery.id), "before_rider_id": None, "after_rider_id": str(back)}


COMMANDS: dict[CommandKind, type[DispatchCommand]] = {c.kind: c for c in (AssignRider, ReassignRider, RevokeRider)}


class DispatchCommandService:
    """The invoker: runs a command, writes its command_log row and the audit row in ONE transaction."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snapshot_delivery(self, delivery_id: uuid.UUID) -> dict[str, Any] | None:
        d = await self.uow.session.get(Delivery, delivery_id, populate_existing=True)
        return None if d is None else {"status": d.status, "rider_id": d.rider_id, "version": d.version}

    async def _snapshot_command(self, command_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(CommandLog, command_id)
        return None if row is None else {"kind": row.kind, "target_id": row.target_id, "params": row.params}

    @audit_log("delivery.command", entity="delivery", entity_arg="delivery_id", snapshot="_snapshot_delivery")
    async def run(self, *, delivery_id: uuid.UUID, outlet_id: uuid.UUID, command: DispatchCommand) -> CommandLog:
        assert command.delivery_id == delivery_id  # noqa: S101 - the router builds both from the same path id
        ctx = CommandContext(
            self.uow,
            outlet_id,
            self.actor.subject_id,
            self.container.settings,
            cash_override=command.cash_override_reason is not None,
        )
        params = await command.execute(ctx)
        return await self._log(command.kind, outlet_id, delivery_id, params, undoes=None)

    @audit_log("delivery.command.undo", entity="command", entity_arg="command_id", snapshot="_snapshot_command")
    async def undo(self, *, command_id: uuid.UUID, outlet_id: uuid.UUID) -> CommandLog:
        original = (
            await self.uow.session.scalars(
                select(CommandLog)
                .where(CommandLog.id == command_id, CommandLog.outlet_id == outlet_id, CommandLog.target_type == TARGET)
                .with_for_update()  # LOCK 1: two undos of one command serialise here
            )
        ).one_or_none()
        if original is None:
            raise NotFoundError("Command not found")
        if original.undoes_id is not None:
            raise CommandNotUndoableError("An undo cannot be undone; run the command again instead.")
        if await self.uow.session.scalar(select(CommandLog.id).where(CommandLog.undoes_id == original.id)):
            raise CommandNotUndoableError("This command was already undone.")
        command = COMMANDS[CommandKind(original.kind)].from_log(original.target_id, original.params)
        ctx = CommandContext(self.uow, outlet_id, self.actor.subject_id, self.container.settings)
        params = await command.undo(ctx, original.params)
        return await self._log(command.kind, outlet_id, original.target_id, params, undoes=original.id)

    async def _log(
        self,
        kind: CommandKind,
        outlet_id: uuid.UUID,
        delivery_id: uuid.UUID,
        params: dict[str, Any],
        *,
        undoes: uuid.UUID | None,
    ) -> CommandLog:
        row = CommandLog(
            kind=kind,
            outlet_id=outlet_id,
            target_type=TARGET,
            target_id=delivery_id,
            actor_id=self.actor.subject_id,
            params=params,
            undoes_id=undoes,
        )
        self.uow.session.add(row)
        try:
            await self.uow.session.flush()
        except IntegrityError:  # uq_command_log_undoes: the backstop behind the row lock above
            raise CommandNotUndoableError("This command was already undone.") from None
        await self.uow.session.refresh(row)
        return row
