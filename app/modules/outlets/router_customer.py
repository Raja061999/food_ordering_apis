"""
PURPOSE:    Customer location endpoints under /api/v1/customer: nearby outlets (ST_DWithin + KNN) and serviceability
            (which outlet's delivery zone covers my address).
LAYER:      modules / outlets (HTTP)
DEPENDS ON: modules.outlets.service
USED BY:    app.api.customer_app

Public (no login needed to browse); the global rate limiter applies. Live open state is computed per request
(manual switch + timings + holidays in the outlet's timezone), never cached.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.docs import describe
from app.common.static_data.catalog import NEARBY_MAX_RADIUS_KM, NEARBY_MAX_RESULTS
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import get_request_uow
from app.modules.outlets.schemas import Lat, Lng, NearbyOutletOut, ServiceabilityOut
from app.modules.outlets.service import OutletService

router = APIRouter(tags=["Customer - Outlets"])
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
PUBLIC = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)


@router.get(
    "/outlets/nearby",
    summary="Outlets near me",
    description=describe(
        f"ACTIVE outlets within `radius_km` (max {NEARBY_MAX_RADIUS_KM}) of the point, nearest first "
        f"(max {NEARBY_MAX_RESULTS}), each with `distance_m` and live `is_open_now`.",
        who="Anyone",
        notes="**Query cost:** 3 queries (GiST-indexed ST_DWithin + KNN ordering; timings; holidays).",
    ),
    operation_id="customer_outlets_nearby",
    response_model=Envelope[list[NearbyOutletOut]],
    responses=responses_for(*PUBLIC),
)
async def nearby(
    request: Request,
    uow: Uow,
    lat: Annotated[Lat, Query()],
    lng: Annotated[Lng, Query()],
    radius_km: Annotated[float, Query(gt=0, le=NEARBY_MAX_RADIUS_KM)] = 10,
) -> dict[str, Any]:
    """Nearby outlets."""
    found = await OutletService(uow, request.state.container).nearby(lat=lat, lng=lng, radius_km=radius_km)
    return ok(
        [
            NearbyOutletOut(
                id=n.row.outlet.id,
                code=n.row.outlet.code,
                name=n.row.outlet.name,
                address_line=n.row.outlet.address_line,
                lat=n.row.lat,
                lng=n.row.lng,
                distance_m=round(n.row.distance_m or 0),
                is_open_now=n.open_now,
            ).model_dump(mode="json")
            for n in found
        ]
    )


@router.get(
    "/serviceability",
    summary="Can you deliver to this point?",
    description=describe(
        "Every active delivery zone (of an ACTIVE outlet) that covers the point, fastest then cheapest first. "
        "`serviceable=false` with no options when the point is outside every zone.",
        who="Anyone",
        notes="**Query cost:** 3 queries (GiST-indexed ST_Covers; timings; holidays).",
    ),
    operation_id="customer_serviceability",
    response_model=Envelope[ServiceabilityOut],
    responses=responses_for(*PUBLIC),
)
async def serviceability(
    request: Request, uow: Uow, lat: Annotated[Lat, Query()], lng: Annotated[Lng, Query()]
) -> dict[str, Any]:
    """Serviceability."""
    options = await OutletService(uow, request.state.container).serviceability(lat=lat, lng=lng)
    return ok(
        ServiceabilityOut(
            serviceable=bool(options),
            options=[
                {
                    "outlet_id": str(o.zone.outlet.id),
                    "outlet_name": o.zone.outlet.name,
                    "zone": o.zone.zone_name,
                    "fee_paise": o.zone.fee_paise,
                    "min_order_paise": o.zone.min_order_paise,
                    "eta_minutes": o.zone.eta_minutes,
                    "is_open_now": o.open_now,
                }
                for o in options
            ],
        ).model_dump(mode="json")
    )
