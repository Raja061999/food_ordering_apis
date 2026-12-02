"""
PURPOSE:    Coupon admin endpoints under /api/v1/admin/coupons: CRUD, activate/deactivate, scopes, allowlist, report.
LAYER:      modules / coupons (HTTP)
DEPENDS ON: modules.coupons.admin_service, modules.rbac.dependencies
USED BY:    app.api.admin_app

RULE: routes pass when the permission is held anywhere (`any_outlet=True`); CouponAdminService then checks the
      coupon's own outlet (global coupons need a GLOBAL grant; a coupon outside the caller's read scope is 404).
RULE: every write is audited (@audit_log in the service) and bumps the coupon list cache version after commit.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.docs import describe
from app.common.static_data.coupons import MIN_RECOMMENDED_CODE_LENGTH, CouponStatus
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.coupons.admin_service import CouponAdminService
from app.modules.coupons.models import Coupon
from app.modules.coupons.schemas import (
    AllowlistOut,
    AllowlistRequest,
    CouponCreateRequest,
    CouponOut,
    CouponUpdateRequest,
    ReportOut,
    ScopeOut,
    ScopesRequest,
    VersionRequest,
)
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/coupons", tags=["Admin - Coupons"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
ONE = (*READ, E.NOT_FOUND)
WRITE = (*ONE, E.VALIDATION_ERROR, E.STALE_VERSION, E.SERVICE_UNAVAILABLE)
STAFF = "Staff with the permission (global grant, or a grant for the coupon's outlet)"
SCOPE = "global for global coupons; the coupon's outlet otherwise"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> CouponAdminService:
    return CouponAdminService(uow, request.state.container, access.principal, access.permissions)


def _out(coupon: Coupon) -> dict[str, Any]:
    return CouponOut.model_validate(coupon, from_attributes=True).model_dump(mode="json")


# ---------------------------------------------------------------- coupons
@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a coupon",
    description=describe(
        "Creates a DRAFT coupon (activate it with `POST /coupons/{id}/activate`). Omit `code` to get a "
        "server-generated 10-character code from an unambiguous alphabet. All amounts are integer paise and "
        "percentages integer basis points (2000 = 20 %); floats are rejected.",
        who=STAFF,
        permission=Perm.COUPON_CREATE,
        scope="global grant for `outlet_id=null`; a grant for that outlet otherwise",
        rules="PERCENT: `percent_bps` 1..10000 (+ optional `max_discount_paise`); FLAT: `flat_paise` > 0; "
        "FREE_DELIVERY / BOGO: neither. `valid_to > valid_from`. Code unique case-insensitively (409 "
        f"COUPON_CODE_TAKEN). Codes shorter than {MIN_RECOMMENDED_CODE_LENGTH} characters are accepted with a "
        "warning in `meta.warnings` (easy to guess).",
        side_effects="audit `coupon.create`.",
    ),
    operation_id="admin_coupons_create",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE, E.COUPON_CODE_TAKEN),
)
@require_permissions(Perm.COUPON_CREATE, any_outlet=True)
async def create_coupon(body: CouponCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create coupon."""
    coupon = await _service(request, uow, access).create(data=body.model_dump())
    warnings = []
    if body.code is not None and len(body.code) < MIN_RECOMMENDED_CODE_LENGTH:
        warnings.append(
            f"Short code ({len(body.code)} characters): easy to guess. Prefer {MIN_RECOMMENDED_CODE_LENGTH}+ "
            "characters or a generated code for limited or targeted coupons."
        )
    return ok(_out(coupon), message="Coupon created", meta={"warnings": warnings})


@router.get(
    "",
    summary="List coupons",
    description=describe(
        "Coupons the caller can see, newest first (keyset: pass the last `id` as `before_id`). An outlet-scoped "
        "grant sees only its outlets' coupons.",
        who=STAFF,
        permission=Perm.COUPON_READ,
        scope="any scope; rows filtered to the caller's outlets",
    ),
    operation_id="admin_coupons_list",
    response_model=Envelope[list[CouponOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.COUPON_READ, any_outlet=True)
async def list_coupons(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status_filter: Annotated[CouponStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before_id: Annotated[uuid.UUID | None, Query()] = None,
) -> dict[str, Any]:
    """List coupons."""
    rows = await _service(request, uow, access).list_coupons(status=status_filter, limit=limit, before_id=before_id)
    return ok([_out(c) for c in rows], meta={"next_before_id": str(rows[-1].id) if len(rows) == limit else None})


@router.get(
    "/report",
    summary="Coupon usage report",
    description=describe(
        "Redeemed uses in `[since, until)` (default: the last 30 days, max 366): per day (Asia/Kolkata), total "
        "discount given, and the top 10 coupons. Only REDEEMED uses count (not reservations or releases).",
        who=STAFF,
        permission=Perm.COUPON_READ,
        scope="any scope; restricted to the caller's outlets' coupons",
        notes="**Query cost:** 3 aggregate queries on the partial index `ix_coupon_redemptions_redeemed`.",
    ),
    operation_id="admin_coupons_report",
    response_model=Envelope[ReportOut],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.COUPON_READ, any_outlet=True)
async def coupon_report(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
) -> dict[str, Any]:
    """Usage report."""
    report = await _service(request, uow, access).report(since=since, until=until)
    return ok(ReportOut.model_validate(report).model_dump(mode="json"))


@router.get(
    "/{coupon_id}",
    summary="Get a coupon",
    description=describe(
        "One coupon with its live counters (`reserved_count`, `redeemed_count`) and `version`.",
        who=STAFF,
        permission=Perm.COUPON_READ,
        scope=SCOPE,
    ),
    operation_id="admin_coupons_get",
    response_model=Envelope[CouponOut],
    responses=responses_for(*ONE),
)
@require_permissions(Perm.COUPON_READ, any_outlet=True)
async def get_coupon(coupon_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get coupon."""
    return ok(_out(await _service(request, uow, access).get(coupon_id)))


@router.patch(
    "/{coupon_id}",
    summary="Update a coupon",
    description=describe(
        "Partial update with optimistic locking (`version` from your last read). `type` and `outlet_id` cannot "
        "change. Send `null` to clear `percent_bps`, `flat_paise`, `max_discount_paise` or a limit.",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        rules="The merged coupon must satisfy the per-type rule and `valid_to > valid_from`. Counter changes from "
        "checkouts do not change `version`.",
        side_effects="audit `coupon.update`; coupon list cache version bump.",
    ),
    operation_id="admin_coupons_update",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE, E.COUPON_CODE_TAKEN),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def update_coupon(
    coupon_id: uuid.UUID, body: CouponUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update coupon."""
    changes = body.model_dump(exclude_unset=True)
    version = changes.pop("version")
    coupon = await _service(request, uow, access).update(coupon_id=coupon_id, version=version, changes=changes)
    return ok(_out(coupon), message="Coupon updated")


@router.post(
    "/{coupon_id}/activate",
    summary="Activate a coupon",
    description=describe(
        "DRAFT/INACTIVE -> ACTIVE. Applies to carts inside its validity window from now on.",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        rules="Refused (422) when `valid_to` has already passed.",
        side_effects="audit `coupon.activate`; coupon list cache version bump.",
    ),
    operation_id="admin_coupons_activate",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def activate_coupon(
    coupon_id: uuid.UUID, body: VersionRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Activate."""
    coupon = await _service(request, uow, access).activate(coupon_id=coupon_id, version=body.version)
    return ok(_out(coupon), message="Coupon activated")


@router.post(
    "/{coupon_id}/deactivate",
    summary="Deactivate a coupon",
    description=describe(
        "ACTIVE -> INACTIVE. New validations and reservations fail; existing reservations can still be redeemed "
        "(the customer already saw the price).",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        side_effects="audit `coupon.deactivate`; coupon list cache version bump.",
    ),
    operation_id="admin_coupons_deactivate",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def deactivate_coupon(
    coupon_id: uuid.UUID, body: VersionRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Deactivate."""
    coupon = await _service(request, uow, access).deactivate(coupon_id=coupon_id, version=body.version)
    return ok(_out(coupon), message="Coupon deactivated")


@router.delete(
    "/{coupon_id}",
    summary="Delete a coupon",
    description=describe(
        "Soft delete (the code becomes reusable). Reservations already held can still be redeemed or released.",
        who=STAFF,
        permission=Perm.COUPON_DELETE,
        scope=SCOPE,
        side_effects="audit `coupon.delete`; coupon list cache version bump.",
    ),
    operation_id="admin_coupons_delete",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_DELETE, any_outlet=True)
async def delete_coupon(
    coupon_id: uuid.UUID,
    version: Annotated[int, Query(description="The `version` you read (optimistic lock)")],
    request: Request,
    uow: Uow,
    access: AdminAccess,
) -> dict[str, Any]:
    """Delete coupon."""
    coupon = await _service(request, uow, access).delete(coupon_id=coupon_id, version=version)
    return ok(_out(coupon), message="Coupon deleted")


# ---------------------------------------------------------------- scopes
@router.get(
    "/{coupon_id}/scopes",
    summary="Coupon scopes",
    description=describe(
        "Categories (with their sub-categories), products and variants the coupon is limited to. Empty = every "
        "item is eligible.",
        who=STAFF,
        permission=Perm.COUPON_READ,
        scope=SCOPE,
    ),
    operation_id="admin_coupons_scopes_get",
    response_model=Envelope[list[ScopeOut]],
    responses=responses_for(*ONE),
)
@require_permissions(Perm.COUPON_READ, any_outlet=True)
async def get_scopes(coupon_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get scopes."""
    scopes = await _service(request, uow, access).scopes(coupon_id)
    return ok([ScopeOut(scope_type=t, target_id=i).model_dump(mode="json") for t, i in sorted(scopes)])


@router.put(
    "/{coupon_id}/scopes",
    summary="Replace coupon scopes",
    description=describe(
        "Replaces the whole scope list (max 200). Every target must exist.",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        side_effects="audit `coupon.scopes.replace`; bumps the coupon `version`; list cache version bump.",
    ),
    operation_id="admin_coupons_scopes_replace",
    response_model=Envelope[list[ScopeOut]],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def replace_scopes(
    coupon_id: uuid.UUID, body: ScopesRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Replace scopes."""
    service = _service(request, uow, access)
    await service.replace_scopes(
        coupon_id=coupon_id, version=body.version, scopes=[(s.scope_type, s.target_id) for s in body.scopes]
    )
    scopes = await service.scopes(coupon_id)
    return ok([ScopeOut(scope_type=t, target_id=i).model_dump(mode="json") for t, i in sorted(scopes)])


# ---------------------------------------------------------------- allowlist
@router.get(
    "/{coupon_id}/allowlist",
    summary="Coupon allowlist",
    description=describe(
        "Customers a targeted coupon is offered to (phone masked), keyset by customer id (`after`).",
        who=STAFF,
        permission=Perm.COUPON_READ,
        scope=SCOPE,
    ),
    operation_id="admin_coupons_allowlist_list",
    response_model=Envelope[list[AllowlistOut]],
    responses=responses_for(*ONE, E.VALIDATION_ERROR),
)
@require_permissions(Perm.COUPON_READ, any_outlet=True)
async def list_allowlist(
    coupon_id: uuid.UUID,
    request: Request,
    uow: Uow,
    access: AdminAccess,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    after: Annotated[uuid.UUID | None, Query()] = None,
) -> dict[str, Any]:
    """List allowlist."""
    rows = await _service(request, uow, access).allowlist(coupon_id, limit=limit, after=after)
    return ok(
        [AllowlistOut(customer_id=c, phone_masked=p, added_at=a).model_dump(mode="json") for c, p, a in rows],
        meta={"next_after": str(rows[-1][0]) if len(rows) == limit else None},
    )


@router.post(
    "/{coupon_id}/allowlist",
    summary="Add customers to the allowlist",
    description=describe(
        "Adds up to 500 customers (idempotent: already-listed ones are ignored). Only matters for `targeted` coupons.",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        side_effects="audit `coupon.allowlist.add` (size before/after).",
    ),
    operation_id="admin_coupons_allowlist_add",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def add_allowlist(
    coupon_id: uuid.UUID, body: AllowlistRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Allowlist add."""
    coupon = await _service(request, uow, access).allowlist_add(coupon_id=coupon_id, customer_ids=body.customer_ids)
    return ok(_out(coupon), message="Customers added")


@router.post(
    "/{coupon_id}/allowlist/remove",
    summary="Remove customers from the allowlist",
    description=describe(
        "Removes up to 500 customers (idempotent). Existing reservations are not affected.",
        who=STAFF,
        permission=Perm.COUPON_UPDATE,
        scope=SCOPE,
        side_effects="audit `coupon.allowlist.remove` (size before/after).",
    ),
    operation_id="admin_coupons_allowlist_remove",
    response_model=Envelope[CouponOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.COUPON_UPDATE, any_outlet=True)
async def remove_allowlist(
    coupon_id: uuid.UUID, body: AllowlistRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Allowlist remove."""
    service = _service(request, uow, access)
    coupon = await service.allowlist_remove(coupon_id=coupon_id, customer_ids=body.customer_ids)
    return ok(_out(coupon), message="Customers removed")
