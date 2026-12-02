"""
PURPOSE:    @audit_log: wraps an admin write use case so it records {actor, action, entity, before, after,
            request_id, trace_id, ip} in audit_logs, in the SAME transaction as the change, then commits.
LAYER:      modules / audit
DEPENDS ON: modules.audit.models, core.context, core.uow
USED BY:    modules.rbac.service, modules.admin_users.service, modules.auth.service_admin (force logout)

Contract for decorated methods (enforced at call time):
  - the method belongs to a service exposing `self.uow` (UnitOfWork) and `self.actor` (Principal)
  - it is called with KEYWORD arguments; `entity_arg` names the kwarg holding the entity id (None for creates:
    the id is then read from the returned object's `.id`)
  - it does NOT commit; the decorator writes the audit row and commits both together
  - `snapshot` names an async method `(entity_id) -> dict | None` describing the entity (no secrets!)
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import orjson

from app.core.context import get_request_context
from app.core.logging import LoggerName, get_logger
from app.core.uow import UnitOfWork
from app.modules.audit.models import AuditLog
from app.modules.auth.principal import Principal

audit_logger = get_logger(LoggerName.AUDIT)
T = TypeVar("T")


class AuditedService(Protocol):
    """What @audit_log needs from the service instance."""

    uow: UnitOfWork
    actor: Principal


def _json(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Make UUIDs/datetimes JSON-native for the JSONB column."""
    return None if value is None else orjson.loads(orjson.dumps(value, default=str))


def audit_log(
    action: str, *, entity: str, entity_arg: str | None, snapshot: str, snapshot_kwargs: bool = False
) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    """
    PATTERN: Decorator (Python function decorator). Adds auditing around a use case without the use case knowing.

    WHY: "every admin write is audited" must not depend on each developer remembering to write an audit row, and
        the row must be atomic with the change (no change without its audit entry, no audit entry for a rolled-back
        change). Wrapping the use case and owning its COMMIT guarantees both.

    HOW TO EXTEND: decorate a new service method:
        @audit_log("role.update", entity="role", entity_arg="role_id", snapshot="_snapshot_role")
        async def update_role(self, *, role_id: UUID, ...) -> Role: ...   # no commit inside

    `snapshot_kwargs=True`: the snapshot is called as `snap(**call_kwargs)` (for entities keyed by more than one id,
        e.g. an outlet override = (outlet_id, variant_id)); `entity_arg` still names the recorded entity id.

    USED BY: RbacService (all writes), AdminUserService (create/activate/deactivate), AdminAuthService.force_logout.
    """

    def decorator(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(self: AuditedService, *args: Any, **kwargs: Any) -> T:
            if args:
                raise TypeError(f"@audit_log methods must be called with keyword arguments: {fn.__qualname__}")
            snap_fn: Callable[..., Awaitable[dict[str, Any] | None]] = getattr(self, snapshot)
            entity_id: uuid.UUID | None = kwargs.get(entity_arg) if entity_arg else None

            async def snap(target: uuid.UUID) -> dict[str, Any] | None:
                return await (snap_fn(**kwargs) if snapshot_kwargs else snap_fn(target))

            # STEP 1: before, the use case, after: all inside one open transaction.
            before = await snap(entity_id) if entity_id is not None else None
            result = await fn(self, **kwargs)
            target_id = entity_id if entity_id is not None else getattr(result, "id", None)
            after = await snap(target_id) if target_id is not None else None

            # STEP 2: the audit row joins the same transaction, then ONE commit for both.
            ctx = get_request_context()
            self.uow.session.add(
                AuditLog(
                    actor_id=self.actor.subject_id,
                    actor_audience=self.actor.audience.value,
                    action=action,
                    entity_type=entity,
                    entity_id=str(target_id) if target_id is not None else None,
                    before=_json(before),
                    after=_json(after),
                    request_id=ctx.request_id if ctx else None,
                    trace_id=ctx.trace_id if ctx else None,
                    ip=(ctx.scope or {}).get("client", (None,))[0] if ctx and ctx.scope else None,
                )
            )
            await self.uow.commit()
            audit_logger.info(
                "audit.write",
                action=action,
                entity_type=entity,
                entity_id=str(target_id),
                actor_id=str(self.actor.subject_id),
            )
            return result

        wrapper.__audit_action__ = action  # type: ignore[attr-defined]
        return wrapper

    return decorator
