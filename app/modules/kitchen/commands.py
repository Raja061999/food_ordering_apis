"""
PURPOSE:    Undoable kitchen commands (SPEC 1A item 13): AssignChef / RevokeChef with execute() / undo(), each run
            recorded in command_log (who, what, before / after) and audited; an undo is a new command_log row that
            points at the command it reverted.
LAYER:      modules / kitchen (application)
DEPENDS ON: kitchen (models, states, events, errors), audit (@audit_log), core
USED BY:    kitchen.router_admin (assign / revoke / undo)

RULES:
  - only an OPEN ticket (QUEUED / IN_PROGRESS) changes chef; the chef must be an active, on-shift chef of the SAME
    outlet (409 CHEF_NOT_ON_SHIFT otherwise).
  - undo only while the ticket still shows what the command did (its chef is the command's `after`, it is still
    open) and only once (uq_command_log_undoes): anything else -> 409 COMMAND_NOT_UNDOABLE. Undo of an undo
    (redo) is not offered: run the command again.
LOCK ORDER: command_log row (undo only) -> kot row. Never an order row: a chef change does not touch the order.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.common.static_data.commands import CommandKind
from app.common.static_data.kitchen import KotEvent
from app.core.container import AppContainer
from app.core.exceptions import ConflictError, NotFoundError
from app.core.uow import UnitOfWork
from app.modules.audit.decorator import audit_log
from app.modules.auth.principal import Principal
from app.modules.kitchen.errors import ChefNotOnShiftError, CommandNotUndoableError, InvalidKotTransitionError
from app.modules.kitchen.events import kot_event
from app.modules.kitchen.models import ChefProfile, CommandLog, Kot
from app.modules.kitchen.states import KotStateMachine, kot_state

TARGET = "kot"


@dataclass(frozen=True, slots=True)
class CommandContext:
    uow: UnitOfWork
    outlet_id: uuid.UUID
    actor_id: uuid.UUID


class KitchenCommand(ABC):
    """
    PATTERN:      Command.
    WHY:          A manager's "give ticket 42 to Ravi" is an object: it can be logged with exactly what it changed,
                  audited, listed, and UNDONE later from that record ("put it back"), without the router knowing how.
                  The same shape carries the POS actions in 7c (AddItem, ApplyDiscount, VoidBill).
    HOW TO EXTEND: subclass with a `kind` (a CommandKind member), implement execute() -> params (the before / after
                  that undo needs), override undo(params) / from_log() when the defaults do not fit; register it in
                  COMMANDS.
    USED BY:      KitchenCommandService (the invoker: runs, logs, audits)
    """

    kind: ClassVar[CommandKind]

    def __init__(self, kot_id: uuid.UUID) -> None:
        self.kot_id = kot_id

    @classmethod
    def from_log(cls, kot_id: uuid.UUID, params: dict[str, Any]) -> KitchenCommand:
        """Rebuild the command from its command_log row (to undo it)."""
        return cls(kot_id)

    @abstractmethod
    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        """Apply the change (the caller commits). Returns what undo() needs."""

    async def undo(self, ctx: CommandContext, params: dict[str, Any]) -> dict[str, Any]:
        """Put the ticket's chef back to `before`, if the ticket still shows `after`."""
        kot = await _open_kot(ctx, self.kot_id, undo=True)
        after = params.get("after_chef_id")
        if (str(kot.chef_id) if kot.chef_id else None) != after:
            raise CommandNotUndoableError("The ticket's chef changed since; this command can no longer be undone.")
        before = params.get("before_chef_id")
        if before is not None:
            await _chef_on_shift(ctx, uuid.UUID(before), undo=True)
        await _set_chef(ctx, kot, uuid.UUID(before) if before else None)
        return {"kot_id": str(kot.id), "before_chef_id": after, "after_chef_id": before}


class AssignChef(KitchenCommand):
    kind = CommandKind.ASSIGN_CHEF

    def __init__(self, kot_id: uuid.UUID, chef_id: uuid.UUID) -> None:
        super().__init__(kot_id)
        self.chef_id = chef_id

    @classmethod
    def from_log(cls, kot_id: uuid.UUID, params: dict[str, Any]) -> KitchenCommand:
        return cls(kot_id, uuid.UUID(params["after_chef_id"]))

    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        kot = await _open_kot(ctx, self.kot_id)
        await _chef_on_shift(ctx, self.chef_id)
        before = kot.chef_id
        await _set_chef(ctx, kot, self.chef_id)
        return {
            "kot_id": str(kot.id),
            "before_chef_id": str(before) if before else None,
            "after_chef_id": str(self.chef_id),
        }


class RevokeChef(KitchenCommand):
    kind = CommandKind.REVOKE_CHEF

    async def execute(self, ctx: CommandContext) -> dict[str, Any]:
        kot = await _open_kot(ctx, self.kot_id)
        if kot.chef_id is None:
            raise ConflictError("This ticket has no chef to revoke.")
        before = kot.chef_id
        await _set_chef(ctx, kot, None)
        return {"kot_id": str(kot.id), "before_chef_id": str(before), "after_chef_id": None}


COMMANDS: dict[CommandKind, type[KitchenCommand]] = {AssignChef.kind: AssignChef, RevokeChef.kind: RevokeChef}


async def _open_kot(ctx: CommandContext, kot_id: uuid.UUID, *, undo: bool = False) -> Kot:
    kot = await KotStateMachine(ctx.uow.session).lock(kot_id, outlet_id=ctx.outlet_id)  # LOCK: the ticket
    if kot is None:
        raise NotFoundError("Ticket not found")
    if not kot_state(kot).is_open:
        if undo:
            raise CommandNotUndoableError(f"The ticket is {kot.status}; its chef can no longer change.")
        raise InvalidKotTransitionError(f"The ticket is {kot.status}; its chef can no longer change.")
    return kot


async def _chef_on_shift(ctx: CommandContext, chef_id: uuid.UUID, *, undo: bool = False) -> ChefProfile:
    chef = await ctx.uow.session.get(ChefProfile, chef_id)
    if chef is None or chef.outlet_id != ctx.outlet_id:
        if undo:
            raise CommandNotUndoableError("The previous chef is no longer at this outlet.")
        raise NotFoundError("Chef not found")
    if not (chef.is_active and chef.on_shift):
        if undo:
            raise CommandNotUndoableError("The previous chef is not on shift.")
        raise ChefNotOnShiftError()
    return chef


async def _set_chef(ctx: CommandContext, kot: Kot, chef_id: uuid.UUID | None) -> None:
    kot.chef_id = chef_id
    kot.assigned_at = func.now() if chef_id else None
    await ctx.uow.session.flush()  # ORM UPDATE ... WHERE version = seen (OptimisticLockMixin) under the row lock
    await ctx.uow.session.refresh(kot)
    ctx.uow.add_event(kot_event(kot, KotEvent.ASSIGNED))


class KitchenCommandService:
    """The invoker: runs a command, writes its command_log row and the audit row in ONE transaction."""

    def __init__(self, uow: UnitOfWork, container: AppContainer, actor: Principal) -> None:
        self.uow = uow
        self.container = container
        self.actor = actor

    async def _snapshot_kot(self, kot_id: uuid.UUID) -> dict[str, Any] | None:
        kot = await self.uow.session.get(Kot, kot_id, populate_existing=True)
        if kot is None:
            return None
        return {"status": kot.status, "chef_id": kot.chef_id, "version": kot.version}

    async def _snapshot_command(self, command_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.uow.session.get(CommandLog, command_id)
        return None if row is None else {"kind": row.kind, "target_id": row.target_id, "params": row.params}

    @audit_log("kitchen.command", entity="kot", entity_arg="kot_id", snapshot="_snapshot_kot")
    async def run(self, *, kot_id: uuid.UUID, outlet_id: uuid.UUID, command: KitchenCommand) -> CommandLog:
        assert command.kot_id == kot_id  # noqa: S101 - the router builds both from the same path id
        ctx = CommandContext(self.uow, outlet_id, self.actor.subject_id)
        params = await command.execute(ctx)
        return await self._log(command.kind, outlet_id, kot_id, params, undoes=None)

    @audit_log("kitchen.command.undo", entity="command", entity_arg="command_id", snapshot="_snapshot_command")
    async def undo(self, *, command_id: uuid.UUID, outlet_id: uuid.UUID) -> CommandLog:
        original = (
            await self.uow.session.scalars(
                select(CommandLog)
                .where(CommandLog.id == command_id, CommandLog.outlet_id == outlet_id)
                .with_for_update()  # LOCK 1: two undos of one command serialise here
            )
        ).one_or_none()
        if original is None:
            raise NotFoundError("Command not found")
        if original.undoes_id is not None:
            raise CommandNotUndoableError("An undo cannot be undone; run the command again instead.")
        done = await self.uow.session.scalar(select(CommandLog.id).where(CommandLog.undoes_id == original.id))
        if done is not None:
            raise CommandNotUndoableError("This command was already undone.")
        command = COMMANDS[CommandKind(original.kind)].from_log(original.target_id, original.params)
        params = await command.undo(CommandContext(self.uow, outlet_id, self.actor.subject_id), original.params)
        return await self._log(command.kind, outlet_id, original.target_id, params, undoes=original.id)

    async def _log(
        self,
        kind: CommandKind,
        outlet_id: uuid.UUID,
        kot_id: uuid.UUID,
        params: dict[str, Any],
        *,
        undoes: uuid.UUID | None,
    ) -> CommandLog:
        row = CommandLog(
            kind=kind,
            outlet_id=outlet_id,
            target_type=TARGET,
            target_id=kot_id,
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

    async def history(self, outlet_id: uuid.UUID, *, kot_id: uuid.UUID | None, limit: int) -> list[CommandLog]:
        """PERF: ix_command_log_outlet (outlet_id, created_at DESC); with kot_id: ix_command_log_target."""
        stmt = select(CommandLog).where(CommandLog.outlet_id == outlet_id)
        if kot_id is not None:
            stmt = stmt.where(CommandLog.target_id == kot_id)
        stmt = stmt.order_by(CommandLog.created_at.desc(), CommandLog.id.desc()).limit(limit)
        return list((await self.uow.session.scalars(stmt)).all())
