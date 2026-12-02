"""
PURPOSE:    Outlet admin endpoints under /api/v1/admin/outlets: CRUD, open/close, timings, holidays, delivery zones.
LAYER:      modules / outlets (HTTP)
DEPENDS ON: modules.outlets.service, modules.rbac.dependencies
USED BY:    app.api.admin_app

RULE: outlet-specific routes are checked at the outlet's scope (`outlet_param="outlet_id"`): a manager of outlet A
      gets 403 on outlet B. Create/delete need `outlet:create` globally. Every write is audited (OutletService).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.docs import describe
from app.common.static_data.catalog import OutletStatus
from app.common.static_data.error_codes import ErrorCode as E
from app.common.static_data.permissions_catalogue import Permission as Perm
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.outlets.hours import Window
from app.modules.outlets.repository import OutletRow, ZoneRow
from app.modules.outlets.schemas import (
    HolidayOut,
    HolidayRequest,
    OutletCreateRequest,
    OutletOut,
    OutletUpdateRequest,
    TimingsRequest,
    WindowIn,
    ZoneOut,
    ZoneRequest,
)
from app.modules.outlets.service import OutletService
from app.modules.rbac.dependencies import AdminAccess, require_permissions

router = APIRouter(prefix="/outlets", tags=["Admin - Outlets"])

AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
READ = (*AUTH, E.PERMISSION_DENIED, E.RATE_LIMITED)
WRITE = (*READ, E.VALIDATION_ERROR, E.NOT_FOUND, E.SERVICE_UNAVAILABLE)
STAFF = "Staff with the permission (globally, or for this outlet when scoped)"
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]


def _service(request: Request, uow: UnitOfWork, access: AdminAccess) -> OutletService:
    return OutletService(uow, request.state.container, access.principal)


def _outlet_out(row: OutletRow) -> dict[str, Any]:
    o = row.outlet
    return OutletOut(
        id=o.id,
        code=o.code,
        name=o.name,
        address_line=o.address_line,
        city=o.city,
        state_code=o.state_code,
        pincode=o.pincode,
        lat=row.lat,
        lng=row.lng,
        timezone=o.timezone,
        fssai_number=o.fssai_number,
        gstin=o.gstin,
        invoice_series=o.invoice_series,
        is_open=o.is_open,
        auto_accept=o.auto_accept,
        status=o.status,
        created_at=o.created_at,
    ).model_dump(mode="json")


def _zone_out(z: ZoneRow) -> dict[str, Any]:
    zone = z.zone
    return ZoneOut(
        id=zone.id,
        name=zone.name,
        area=z.geojson,
        fee_paise=zone.fee_paise,
        min_order_paise=zone.min_order_paise,
        eta_minutes=zone.eta_minutes,
        is_active=zone.is_active,
    ).model_dump(mode="json")


def _windows_out(windows: list[Window]) -> list[dict[str, Any]]:
    return [
        WindowIn(weekday=w.weekday, opens_at=w.opens_at, closes_at=w.closes_at).model_dump(mode="json") for w in windows
    ]


# ---------------------------------------------------------------- outlets
@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create an outlet",
    description=describe(
        "Creates a DRAFT outlet at a point (lat/lng stored as PostGIS geography). Activate it with "
        "`PATCH /outlets/{id}` `status=ACTIVE`; open it with `POST /outlets/{id}/open`.",
        who="Head-office staff",
        permission=Perm.OUTLET_CREATE,
        scope="global only",
        rules="`code` unique (409); FSSAI = 14 digits; GSTIN = 15 chars; IANA timezone.",
        side_effects="audit `outlet.create`.",
    ),
    operation_id="admin_outlets_create",
    response_model=Envelope[OutletOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.OUTLET_CREATE)
async def create_outlet(body: OutletCreateRequest, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Create outlet."""
    service = _service(request, uow, access)
    outlet = await service.create(data=body.model_dump())
    return ok(_outlet_out(await service.get(outlet.id)), message="Outlet created")


@router.get(
    "",
    summary="List outlets",
    description=describe(
        "Outlets the caller can see, newest first. Global `outlet:read` sees all; an outlet-scoped grant sees only "
        "those outlets.",
        who=STAFF,
        permission=Perm.OUTLET_READ,
        scope="any scope; rows filtered to the caller's outlets",
    ),
    operation_id="admin_outlets_list",
    response_model=Envelope[list[OutletOut]],
    responses=responses_for(*READ, E.VALIDATION_ERROR),
)
@require_permissions(Perm.OUTLET_READ, any_outlet=True)
async def list_outlets(
    request: Request,
    uow: Uow,
    access: AdminAccess,
    status_: Annotated[OutletStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List outlets."""
    rows = await _service(request, uow, access).list_outlets(
        scope=access.permissions.outlet_scope(Perm.OUTLET_READ), status=status_, limit=limit
    )
    return ok([_outlet_out(r) for r in rows])


@router.get(
    "/{outlet_id}",
    summary="Get an outlet",
    description=describe("One outlet with coordinates.", who=STAFF, permission=Perm.OUTLET_READ, scope="outlet"),
    operation_id="admin_outlets_get",
    response_model=Envelope[OutletOut],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.OUTLET_READ, outlet_param="outlet_id")
async def get_outlet(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get outlet."""
    return ok(_outlet_out(await _service(request, uow, access).get(outlet_id)))


@router.patch(
    "/{outlet_id}",
    summary="Update an outlet",
    description=describe(
        "Partial update; only the sent fields change. Moving the outlet: send `lat` and `lng` together.",
        who=STAFF,
        permission=Perm.OUTLET_MANAGE,
        scope="outlet",
        rules="Leaving ACTIVE also closes the outlet (`is_open=false`).",
        side_effects="audit `outlet.update`; the outlet's catalog cache version is bumped after commit.",
    ),
    operation_id="admin_outlets_update",
    response_model=Envelope[OutletOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.OUTLET_MANAGE, outlet_param="outlet_id")
async def update_outlet(
    outlet_id: uuid.UUID, body: OutletUpdateRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update outlet."""
    service = _service(request, uow, access)
    await service.update(outlet_id=outlet_id, changes=body.model_dump(exclude_unset=True))
    return ok(_outlet_out(await service.get(outlet_id)), message="Outlet updated")


@router.delete(
    "/{outlet_id}",
    summary="Delete an outlet (soft)",
    description=describe(
        "Soft delete: hidden from customers and lists; history (roles, future orders) keeps referencing it.",
        who="Head-office staff",
        permission=Perm.OUTLET_CREATE,
        scope="global only",
        side_effects="audit `outlet.delete`; catalog cache version bump.",
    ),
    operation_id="admin_outlets_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.OUTLET_CREATE)
async def delete_outlet(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Delete outlet."""
    await _service(request, uow, access).delete(outlet_id=outlet_id)
    return ok(None, message="Outlet deleted")


async def _set_open(outlet_id: uuid.UUID, request: Request, uow: UnitOfWork, access: AdminAccess, value: bool) -> Any:
    service = _service(request, uow, access)
    await service.set_open(outlet_id=outlet_id, is_open=value)
    return ok(_outlet_out(await service.get(outlet_id)), message="Outlet opened" if value else "Outlet closed")


@router.post(
    "/{outlet_id}/open",
    summary="Open an outlet (manual switch)",
    description=describe(
        "Turns the manual switch on. Customers see it open only inside its timings and not on a holiday.",
        who=STAFF,
        permission=Perm.OUTLET_MANAGE,
        scope="outlet",
        rules="Only ACTIVE outlets can open (409).",
        side_effects="audit `outlet.open_state`; catalog cache version bump.",
    ),
    operation_id="admin_outlets_open",
    response_model=Envelope[OutletOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.OUTLET_MANAGE, outlet_param="outlet_id")
async def open_outlet(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Open."""
    result: dict[str, Any] = await _set_open(outlet_id, request, uow, access, True)
    return result


@router.post(
    "/{outlet_id}/close",
    summary="Close an outlet (manual switch)",
    description=describe(
        "Turns the manual switch off (e.g. kitchen overloaded).",
        who=STAFF,
        permission=Perm.OUTLET_MANAGE,
        scope="outlet",
        side_effects="audit `outlet.open_state`; catalog cache version bump.",
    ),
    operation_id="admin_outlets_close",
    response_model=Envelope[OutletOut],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.OUTLET_MANAGE, outlet_param="outlet_id")
async def close_outlet(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Close."""
    result: dict[str, Any] = await _set_open(outlet_id, request, uow, access, False)
    return result


# ---------------------------------------------------------------- timings & holidays
@router.get(
    "/{outlet_id}/timings",
    summary="Weekly opening hours",
    description=describe("The weekly schedule (0 = Monday).", who=STAFF, permission=Perm.OUTLET_READ, scope="outlet"),
    operation_id="admin_outlets_timings_get",
    response_model=Envelope[list[WindowIn]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.OUTLET_READ, outlet_param="outlet_id")
async def get_timings(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """Get timings."""
    return ok(_windows_out(await _service(request, uow, access).timings(outlet_id)))


@router.put(
    "/{outlet_id}/timings",
    summary="Replace weekly opening hours",
    description=describe(
        "Replaces the whole schedule. A window with `closes_at <= opens_at` runs past midnight (e.g. 18:00-02:00).",
        who=STAFF,
        permission=Perm.OUTLET_TIMINGS_MANAGE,
        scope="outlet",
        rules="Windows on the same weekday must not overlap (400).",
        side_effects="audit `outlet.timings.replace`.",
    ),
    operation_id="admin_outlets_timings_replace",
    response_model=Envelope[list[WindowIn]],
    responses=responses_for(*WRITE, E.BAD_REQUEST),
)
@require_permissions(Perm.OUTLET_TIMINGS_MANAGE, outlet_param="outlet_id")
async def replace_timings(
    outlet_id: uuid.UUID, body: TimingsRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Replace timings."""
    windows = [Window(w.weekday, w.opens_at, w.closes_at) for w in body.windows]
    await _service(request, uow, access).replace_timings(outlet_id=outlet_id, windows=windows)
    return ok(_windows_out(windows), message="Timings saved")


@router.get(
    "/{outlet_id}/holidays",
    summary="List holidays",
    description=describe("Closed days (outlet-local dates).", who=STAFF, permission=Perm.OUTLET_READ, scope="outlet"),
    operation_id="admin_outlets_holidays_list",
    response_model=Envelope[list[HolidayOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.OUTLET_READ, outlet_param="outlet_id")
async def list_holidays(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List holidays."""
    days = await _service(request, uow, access).holidays(outlet_id)
    return ok([HolidayOut.model_validate(h).model_dump(mode="json") for h in days])


@router.post(
    "/{outlet_id}/holidays",
    status_code=status.HTTP_201_CREATED,
    summary="Add a holiday",
    description=describe(
        "Marks a day closed. Overnight windows starting the day before still end at their closing time.",
        who=STAFF,
        permission=Perm.OUTLET_TIMINGS_MANAGE,
        scope="outlet",
        rules="One entry per day (409).",
        side_effects="audit `outlet.holiday.add`.",
    ),
    operation_id="admin_outlets_holidays_add",
    response_model=Envelope[HolidayOut],
    responses=responses_for(*WRITE, E.CONFLICT),
)
@require_permissions(Perm.OUTLET_TIMINGS_MANAGE, outlet_param="outlet_id")
async def add_holiday(
    outlet_id: uuid.UUID, body: HolidayRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Add holiday."""
    holiday = await _service(request, uow, access).add_holiday(outlet_id=outlet_id, day=body.day, reason=body.reason)
    return ok(HolidayOut.model_validate(holiday).model_dump(mode="json"), message="Holiday added")


@router.delete(
    "/{outlet_id}/holidays/{holiday_id}",
    summary="Remove a holiday",
    description=describe(
        "Removes a closed day.",
        who=STAFF,
        permission=Perm.OUTLET_TIMINGS_MANAGE,
        scope="outlet",
        side_effects="audit `outlet.holiday.delete`.",
    ),
    operation_id="admin_outlets_holidays_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.OUTLET_TIMINGS_MANAGE, outlet_param="outlet_id")
async def delete_holiday(
    outlet_id: uuid.UUID, holiday_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Delete holiday."""
    await _service(request, uow, access).delete_holiday(outlet_id=outlet_id, holiday_id=holiday_id)
    return ok(None, message="Holiday removed")


# ---------------------------------------------------------------- delivery zones
@router.get(
    "/{outlet_id}/zones",
    summary="List delivery zones",
    description=describe(
        "Zones with their polygons as GeoJSON.", who=STAFF, permission=Perm.OUTLET_READ, scope="outlet"
    ),
    operation_id="admin_outlets_zones_list",
    response_model=Envelope[list[ZoneOut]],
    responses=responses_for(*READ, E.NOT_FOUND),
)
@require_permissions(Perm.OUTLET_READ, outlet_param="outlet_id")
async def list_zones(outlet_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess) -> dict[str, Any]:
    """List zones."""
    return ok([_zone_out(z) for z in await _service(request, uow, access).zones(outlet_id)])


ZONE_RULES = (
    "`area` is a GeoJSON Polygon `[[lng, lat], ...]` with one closed ring (first = last), at most 2000 points. "
    "PostGIS rejects self-intersecting or tiny (< 1000 m²) shapes with 422 INVALID_GEOMETRY and the reason."
)


@router.post(
    "/{outlet_id}/zones",
    status_code=status.HTTP_201_CREATED,
    summary="Create a delivery zone",
    description=describe(
        "Adds a delivery polygon with its fee, minimum order and ETA.",
        who=STAFF,
        permission=Perm.OUTLET_ZONE_MANAGE,
        scope="outlet",
        rules=ZONE_RULES,
        side_effects="audit `outlet.zone.create`.",
    ),
    operation_id="admin_outlets_zones_create",
    response_model=Envelope[ZoneOut],
    responses=responses_for(*WRITE, E.INVALID_GEOMETRY),
)
@require_permissions(Perm.OUTLET_ZONE_MANAGE, outlet_param="outlet_id")
async def create_zone(
    outlet_id: uuid.UUID, body: ZoneRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Create zone."""
    service = _service(request, uow, access)
    zone = await service.create_zone(outlet_id=outlet_id, data=body.model_dump(exclude={"area"}), area=body.area)
    row = next(z for z in await service.zones(outlet_id) if z.zone.id == zone.id)
    return ok(_zone_out(row), message="Zone created")


@router.put(
    "/{outlet_id}/zones/{zone_id}",
    summary="Replace a delivery zone",
    description=describe(
        "Replaces the zone's polygon and terms.",
        who=STAFF,
        permission=Perm.OUTLET_ZONE_MANAGE,
        scope="outlet",
        rules=ZONE_RULES,
        side_effects="audit `outlet.zone.update`.",
    ),
    operation_id="admin_outlets_zones_update",
    response_model=Envelope[ZoneOut],
    responses=responses_for(*WRITE, E.INVALID_GEOMETRY),
)
@require_permissions(Perm.OUTLET_ZONE_MANAGE, outlet_param="outlet_id")
async def update_zone(
    outlet_id: uuid.UUID, zone_id: uuid.UUID, body: ZoneRequest, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Update zone."""
    service = _service(request, uow, access)
    await service.update_zone(
        outlet_id=outlet_id, zone_id=zone_id, data=body.model_dump(exclude={"area"}), area=body.area
    )
    row = next(z for z in await service.zones(outlet_id) if z.zone.id == zone_id)
    return ok(_zone_out(row), message="Zone updated")


@router.delete(
    "/{outlet_id}/zones/{zone_id}",
    summary="Delete a delivery zone",
    description=describe(
        "Removes the zone.",
        who=STAFF,
        permission=Perm.OUTLET_ZONE_MANAGE,
        scope="outlet",
        side_effects="audit `outlet.zone.delete`.",
    ),
    operation_id="admin_outlets_zones_delete",
    response_model=Envelope[None],
    responses=responses_for(*WRITE),
)
@require_permissions(Perm.OUTLET_ZONE_MANAGE, outlet_param="outlet_id")
async def delete_zone(
    outlet_id: uuid.UUID, zone_id: uuid.UUID, request: Request, uow: Uow, access: AdminAccess
) -> dict[str, Any]:
    """Delete zone."""
    await _service(request, uow, access).delete_zone(outlet_id=outlet_id, zone_id=zone_id)
    return ok(None, message="Zone deleted")
