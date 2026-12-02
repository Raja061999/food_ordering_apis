"""
PURPOSE:    Customer coupon endpoints: public coupons at an outlet, my coupons (incl. targeted), validate codes.
LAYER:      modules / coupons (HTTP)
DEPENDS ON: modules.coupons (validation, repository, cache)
USED BY:    app.api.customer_app

RULE: validate answers 200 with the same shape for every outcome (anti-enumeration, see validation.py); only a
      throttled caller gets a different answer (429 COUPON_VALIDATION_LOCKED).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, get_request_uow
from app.modules.coupons.cache import CachedCouponList
from app.modules.coupons.masking import public_rejection
from app.modules.coupons.models import Coupon
from app.modules.coupons.repository import CouponRepository
from app.modules.coupons.schemas import PublicCouponOut, ValidateOut, ValidateRequest
from app.modules.coupons.validation import CouponValidationService, ValidationOutcome
from app.modules.flags.dependencies import flag_service

router = APIRouter(tags=["Customer - Coupons"])
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
PUBLIC = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)


def _public(coupon: Coupon) -> dict[str, Any]:
    return PublicCouponOut.model_validate(coupon, from_attributes=True).model_dump(mode="json")


def _validate_out(outcome: ValidationOutcome) -> dict[str, Any]:
    result, cart = outcome.result, outcome.cart
    variant_of = {line.line_no: line.variant_id for line in cart.lines}
    total = result.item_discount_paise + result.delivery_discount_paise
    return ValidateOut(
        valid=not result.rejected and bool(result.applied),
        items_subtotal_paise=result.items_subtotal_paise,
        delivery_fee_paise=result.delivery_fee_paise,
        item_discount_paise=result.item_discount_paise,
        delivery_discount_paise=result.delivery_discount_paise,
        total_discount_paise=total,
        payable_paise=result.items_subtotal_paise + result.delivery_fee_paise - total,
        applied=[
            {
                "code": a.code,
                "item_discount_paise": a.item_discount_paise,
                "delivery_discount_paise": a.delivery_discount_paise,
                "total_paise": a.total_paise,
                "lines": [
                    {"line_no": no, "variant_id": variant_of[no], "discount_paise": amount}
                    for no, amount in sorted(a.line_allocations.items())
                    if amount > 0
                ],
            }
            for a in result.applied
        ],
        rejected=[public_rejection(r) for r in result.rejected],
        engine_version=result.engine_version,
        rounding_strategy=result.rounding_strategy,
    ).model_dump(mode="json")


@router.get(
    "/outlets/{outlet_id}/coupons",
    summary="Coupons available at an outlet",
    description=describe(
        "ACTIVE, currently valid, non-targeted coupons for this outlet or for every outlet, highest priority first "
        "(max 50). Usage counters are not shown; a listed coupon can still be fully used (validate to be sure).",
        who="Anyone",
        notes="**Query cost:** 0 queries on a cache hit (`X-Cache: hit`), 1 on a miss (partial index "
        "`ix_coupons_active_outlet`). Admin coupon writes invalidate the cache immediately.",
    ),
    operation_id="customer_outlet_coupons",
    response_model=Envelope[list[PublicCouponOut]],
    responses=responses_for(*PUBLIC),
)
async def list_outlet_coupons(outlet_id: uuid.UUID, request: Request, uow: Uow) -> dict[str, Any]:
    """Public coupons at an outlet."""
    container = request.state.container
    cache = CachedCouponList(container.redis, container.settings)

    async def load() -> list[dict[str, Any]]:
        return [_public(c) for c in await uow.repo(CouponRepository).available_for(outlet_id, None)]

    return ok(await cache.get(outlet_id, load), meta={"cache": cache.last_result})


@router.get(
    "/coupons/mine",
    summary="My coupons at an outlet",
    description=describe(
        "Like the public list, plus targeted coupons offered to you personally (`targeted=true`). Never cached.",
        who="Logged-in customer",
        notes="**Query cost:** 1 query.",
    ),
    operation_id="customer_my_coupons",
    response_model=Envelope[list[PublicCouponOut]],
    responses=responses_for(*AUTH, *PUBLIC),
)
async def my_coupons(principal: CurrentCustomer, uow: Uow, outlet_id: Annotated[uuid.UUID, Query()]) -> dict[str, Any]:
    """My coupons."""
    rows = await uow.repo(CouponRepository).available_for(outlet_id, principal.subject_id)
    return ok([_public(c) for c in rows])


@router.post(
    "/coupons/validate",
    summary="Validate coupon codes on a cart",
    description=describe(
        "Prices the cart on the server (outlet price, availability, delivery fee from `lat`/`lng`; none = pickup) "
        "and evaluates up to 10 codes (stacking: priority order, at most `COUPON_MAX_PER_CART` apply). Returns the "
        "discount split into items and delivery, per-line allocation and a reason for every code that did not "
        "apply. Nothing is reserved: checkout (Phase 5) reserves.",
        who="Logged-in customer",
        rules="Always **200 with the same shape**. Codes that do not exist or are not available to you answer "
        "`COUPON_INVALID` (no detail). Specific reasons: `EXPIRED`, `MIN_ORDER` (with `shortfall_paise`), "
        "`NO_ELIGIBLE_ITEMS`, `USAGE_LIMIT_REACHED`, `PER_USER_LIMIT`, `FIRST_ORDER_ONLY`, `NOT_STACKABLE`, "
        "`TOO_MANY_COUPONS`, `DUPLICATE_CODE`. More than 10 failed code attempts in 10 minutes (per customer or "
        "per IP) -> **429 COUPON_VALIDATION_LOCKED** with `Retry-After`. `rounding_strategy` (`half_up` / "
        "`half_even`) is chosen ONCE per cart here by the `coupon.rounding_v2` flag; checkout must reuse the returned "
        "name and amounts (it never re-evaluates the flag).",
        notes="**Query cost:** 8-9 queries on every path (outlet, priced lines, category ancestry, delivery zone if "
        "located, DB clock, coupons by code, scopes, allowlist, active uses).",
    ),
    operation_id="customer_coupons_validate",
    response_model=Envelope[ValidateOut],
    responses=responses_for(*AUTH, *PUBLIC, E.NOT_FOUND, E.COUPON_VALIDATION_LOCKED),
)
async def validate_coupons(
    body: ValidateRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Validate codes."""
    container = request.state.container
    client = request.client
    service = CouponValidationService(uow, container.redis, container.settings, flags=flag_service(container))
    outcome = await service.validate(
        customer_id=principal.subject_id,
        ip=client.host if client else "unknown",
        outlet_id=body.outlet_id,
        items=[(i.variant_id, i.qty) for i in body.items],
        codes=body.codes,
        lat=body.lat,
        lng=body.lng,
    )
    return ok(_validate_out(outcome))
