"""
PURPOSE:    Feature-flag admin endpoints under /api/v1/admin/feature-flags: list, detail + history, explain, create,
            update, kill, unkill, revert.
LAYER:      modules / flags (HTTP)
DEPENDS ON: modules.flags.admin_service, modules.rbac.dependencies
USED BY:    app.api.admin_app

Permissions: feature_flag:read (list / detail / explain), feature_flag:update (create / update / unkill / revert),
feature_flag:kill (kill ONLY: turn the kill switch on). Defaults: ADMIN has read + kill; update needs SUPER_ADMIN or
an explicit grant. Every write: reason required, @audit_log + flag_changes, 409 on a stale version (kill: version
optional).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.feature_flags import Audience, FlagDefinition, SubjectKind
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.flags.admin_service import FlagAdminService
from app.modules.flags.dependencies import flag_service
from app.modules.flags.evaluator import FlagContext
from app.modules.flags.models import FeatureFlag, FlagChange
from app.modules.flags.schemas import (
    ExplainOut,
    FlagChangeOut,
    FlagCreateRequest,
    FlagDetailOut,
    FlagOut,
    FlagUpdateRequest,
    KillRequest,
    VersionedReasonRequest,
)
from app.modules.flags.service import registry_items
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/feature-flags", tags=["Admin - Feature flags"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
ONE = (*READ, E.FLAG_UNKNOWN)
WRITE = (*ONE, E.VALIDATION_ERROR, E.SERVICE_UNAVAILABLE)
STAFF = "Staff with the permission (flags are global; there is no outlet scope)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> FlagAdminService:
    return FlagAdminService(uow, flag_service(request.state.container), access.principal)


def _out(spec: FlagDefinition, row: FeatureFlag | None) -> dict[str, Any]:
    return FlagOut(
        key=spec.key.value,
        description=spec.description,
        owner=spec.owner,
        subject=spec.subject,
        default=spec.default,
        public_name=spec.public_name,
        configured=row is not None,
        enabled=row.enabled if row else False,
        kill_switch=row.kill_switch if row else False,
        rollout_bps=row.rollout_bps if row else 0,
        rules=row.rules if row else [],
        client_visible=row.client_visible if row else spec.client_visible,
        version=row.version if row else None,
        updated_at=row.updated_at if row else None,
    ).model_dump(mode="json")


def _change(c: FlagChange) -> dict[str, Any]:
    return FlagChangeOut.model_validate(c, from_attributes=True).model_dump(mode="json")


@router.get(
    "",
    summary="List feature flags",
    description=describe(
        "Every REGISTERED flag (the registry in code is the source of flags) with its stored state; `configured=false`"
        " means no state yet (every evaluation serves `default`). Rows for unregistered keys are ignored.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_READ,
    ),
    operation_id="admin_flags_list",
    response_model=Envelope[list[FlagOut]],
    responses=responses_for(*READ),
)
@require_permissions(Perm.FEATURE_FLAG_READ)
async def list_flags(request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List flags."""
    rows = await _service(request, uow, access).rows()
    return ok([_out(spec, rows.get(spec.key.value)) for spec in registry_items()])


@router.get(
    "/{key}",
    summary="Get a feature flag",
    description=describe(
        "One flag: definition, stored state and its latest 20 changes (who, when, why, before / after).",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_READ,
    ),
    operation_id="admin_flags_get",
    response_model=Envelope[FlagDetailOut],
    responses=responses_for(*ONE),
)
@require_permissions(Perm.FEATURE_FLAG_READ)
async def get_flag(key: str, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get flag."""
    service = _service(request, uow, access)
    spec = service.registered(key)
    history = [_change(c) for c in await service.history(key)]
    return ok({**_out(spec, await service.row(key)), "history": history})


@router.get(
    "/{key}/explain",
    summary="Explain a flag evaluation",
    description=describe(
        "What THIS server process answers for (flag, subject) right now, and why: value, reason code "
        "(KILL_SWITCH, DISABLED, NO_SUBJECT, DENYLIST, ALLOWLIST, TARGETING_MISS, ROLLOUT_IN, ROLLOUT_OUT, ...), the "
        "subject's bucket (0..9999, ON when < rollout_bps) and the age of the process's snapshot. For outlet flags "
        "the subject is `outlet_id`.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_READ,
        notes="**Query cost:** 0 queries (in-process snapshot).",
    ),
    operation_id="admin_flags_explain",
    response_model=Envelope[ExplainOut],
    responses=responses_for(*ONE, E.VALIDATION_ERROR),
)
@require_permissions(Perm.FEATURE_FLAG_READ)
async def explain_flag(
    key: str,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    subject_id: Annotated[str | None, Query(max_length=64)] = None,
    audience: Annotated[Audience, Query()] = Audience.CUSTOMER,
    outlet_id: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    """Explain."""
    service = _service(request, uow, access)
    ctx = FlagContext(subject_id=subject_id, audience=audience, outlet_id=outlet_id)
    spec, result = service.explain(key, ctx)
    flags = service.flags
    state = flags.state(spec.key.value)
    snap = flags.snapshot
    return ok(
        ExplainOut(
            key=spec.key.value,
            value=result.value,
            reason=result.reason,
            bucket=result.bucket,
            rollout_bps=state.rollout_bps if state else None,
            subject_kind=spec.subject,
            subject_used=outlet_id if spec.subject is SubjectKind.OUTLET else subject_id,
            audience=audience,
            snapshot_version=snap.version if snap else None,
            snapshot_age_s=round(age, 3) if (age := flags.snapshot_age_s()) is not None else None,
        ).model_dump(mode="json")
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Store state for a registered flag",
    description=describe(
        "Creates the stored state of a flag that exists in the registry: disabled, 0 %, no rules. Unknown keys: 404.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_UPDATE,
        side_effects="audit `feature_flag.create`; flag_changes row; every process refreshes.",
    ),
    operation_id="admin_flags_create",
    response_model=Envelope[FlagOut],
    responses=responses_for(*WRITE, E.FLAG_EXISTS),
)
@require_permissions(Perm.FEATURE_FLAG_UPDATE)
async def create_flag(body: FlagCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create flag state."""
    service = _service(request, uow, access)
    row = await service.create(key=body.key, reason=body.reason)
    return ok(_out(service.registered(body.key), row), message="Flag created")


@router.patch(
    "/{key}",
    summary="Update a feature flag",
    description=describe(
        "Change `enabled`, `rollout_bps` (0..10000), `rules` (replaces all) or `client_visible`. A `reason` and the "
        "current `version` are required. The kill switch is NOT accepted here (422): use `/kill` and `/unkill`.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_UPDATE,
        rules="Raising rollout_bps only ADDS subjects (stable sha256 buckets). Rules are data only (allowlist, "
        "denylist, audience, outlet); nothing is evaluated as code.",
        side_effects="audit `feature_flag.update`; flag_changes row; this process applies at once, others via "
        "pub/sub (poll + resync as backstops).",
    ),
    operation_id="admin_flags_update",
    response_model=Envelope[FlagOut],
    responses=responses_for(*WRITE, E.FLAG_NOT_CONFIGURED, E.STALE_VERSION),
)
@require_permissions(Perm.FEATURE_FLAG_UPDATE)
async def update_flag(
    key: str, body: FlagUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update flag."""
    service = _service(request, uow, access)
    changes = body.model_dump(exclude_unset=True, exclude={"version", "reason"}, mode="json")
    if any(v is None for v in changes.values()):
        changes = {k: v for k, v in changes.items() if v is not None}
    row = await service.update(key=key, version=body.version, reason=body.reason, changes=changes)
    return ok(_out(service.registered(key), row), message="Flag updated")


@router.post(
    "/{key}/kill",
    summary="Kill a feature flag (emergency)",
    description=describe(
        "Turns the kill switch ON: every evaluation serves the SAFE default at once. One-directional: clearing it "
        "needs `/unkill` (feature_flag:update). `version` is OPTIONAL so on-call never has to re-fetch during an "
        "incident (a supplied stale version is still 409). Killing an already-killed flag is 409 and writes nothing.",
        who="On-call staff",
        permission=Perm.FEATURE_FLAG_KILL,
        side_effects="audit `feature_flag.kill`; flag_changes row; propagation as for updates.",
    ),
    operation_id="admin_flags_kill",
    response_model=Envelope[FlagOut],
    responses=responses_for(*WRITE, E.FLAG_ALREADY_KILLED, E.STALE_VERSION),
)
@require_permissions(Perm.FEATURE_FLAG_KILL)
async def kill_flag(key: str, body: KillRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Kill."""
    service = _service(request, uow, access)
    row = await service.kill(key=key, reason=body.reason, version=body.version)
    return ok(_out(service.registered(key), row), message="Kill switch on")


@router.post(
    "/{key}/unkill",
    summary="Clear a flag's kill switch",
    description=describe(
        "Turns the kill switch OFF (the flag returns to its rollout / rules). Requires the current `version` and a "
        "`reason`. Deliberately NOT covered by feature_flag:kill, so on-call cannot silently undo their own kill.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_UPDATE,
        side_effects="audit `feature_flag.unkill`; flag_changes row.",
    ),
    operation_id="admin_flags_unkill",
    response_model=Envelope[FlagOut],
    responses=responses_for(*WRITE, E.FLAG_NOT_CONFIGURED, E.FLAG_NOT_KILLED, E.STALE_VERSION),
)
@require_permissions(Perm.FEATURE_FLAG_UPDATE)
async def unkill_flag(
    key: str, body: VersionedReasonRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Unkill."""
    service = _service(request, uow, access)
    row = await service.unkill(key=key, reason=body.reason, version=body.version)
    return ok(_out(service.registered(key), row), message="Kill switch off")


@router.post(
    "/{key}/revert",
    summary="Revert a flag's latest change",
    description=describe(
        "Restores the state before the latest change (enabled, kill switch, rollout, rules, visibility). A revert is "
        "itself a recorded change, so reverting twice re-applies. Requires `version` + `reason`.",
        who=STAFF,
        permission=Perm.FEATURE_FLAG_UPDATE,
        side_effects="audit `feature_flag.revert`; flag_changes row.",
    ),
    operation_id="admin_flags_revert",
    response_model=Envelope[FlagOut],
    responses=responses_for(*WRITE, E.FLAG_NOT_CONFIGURED, E.FLAG_NOTHING_TO_REVERT, E.STALE_VERSION),
)
@require_permissions(Perm.FEATURE_FLAG_UPDATE)
async def revert_flag(
    key: str, body: VersionedReasonRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Revert."""
    service = _service(request, uow, access)
    row = await service.revert(key=key, reason=body.reason, version=body.version)
    return ok(_out(service.registered(key), row), message="Flag reverted")
