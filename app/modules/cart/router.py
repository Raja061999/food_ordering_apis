"""
PURPOSE:    Cart endpoints (customer surface): `/cart` for a signed-in customer (no cart id anywhere: the cart is the
            caller's), `/guest-cart` for a guest holding a token in the `X-Guest-Cart` header.
LAYER:      modules / cart (HTTP)
DEPENDS ON: modules.cart (service, schemas, guest), modules.auth.dependencies, api.docs, api.cache_control
USED BY:    app.api.customer_app

RULES:
  - Responses carry `Cache-Control: no-store`. Postgres is the source of truth: nothing here is cached.
  - The guest token is accepted ONLY from the `X-Guest-Cart` header (never a query string). Missing -> 401;
    unknown, malformed or merged -> 404.
  - Every cart response carries the priced breakdown (`pricing`, 5a-2) computed from Postgres on that request.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.exceptions import NotFoundError, UnauthorizedError
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, customer_bearer, get_current_customer, get_request_uow
from app.modules.auth.principal import Principal
from app.modules.cart.guest import GUEST_HEADER
from app.modules.cart.schemas import (
    AddItemRequest,
    ApplyCouponRequest,
    CartOut,
    CouponApplyOut,
    GuestCartCreatedOut,
    MergeOut,
    SetQtyRequest,
)
from app.modules.cart.service import CartService, LoginRequiredError, Owner

router = APIRouter()  # Cache-Control: no-store comes from NoStoreMiddleware (customer_app), errors included
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
COMMON = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)
ADD_ERRORS = (E.OUTLET_MISMATCH, E.PRODUCT_UNAVAILABLE, E.OUT_OF_STOCK, E.CART_LIMIT_REACHED, E.NOT_FOUND)
CART_TAG, GUEST_TAG = "Customer - Cart", "Customer - Guest cart"
WHO = "A logged-in customer (their own cart)"
WHO_GUEST = "Anyone holding the guest token (`X-Guest-Cart` header)"
GUEST_NOTE = "**Guest token:** the `X-Guest-Cart` header only (never a URL). Missing -> 401; unknown / merged -> 404."
ADD_RULES = (
    "One outlet per cart: an item from another outlet -> 409 OUTLET_MISMATCH unless `replace_cart=true` (empties the "
    "cart and drops its coupon). The variant must be published and available at that outlet (409 "
    "PRODUCT_UNAVAILABLE). Quantities add up, capped at `CART_MAX_QTY_PER_LINE` (20) per line; at most "
    "`CART_MAX_LINES` (50) distinct lines (422 CART_LIMIT_REACHED). An outlet that is not ACTIVE -> 404; one closed "
    "only by its hours or switch still accepts adds (checkout refuses it: OUTLET_CLOSED).\n\n"
    "**Stock (8c-3a, a per-LINE courtesy check):** the line's resulting quantity must be makeable now, else 409 "
    "OUT_OF_STOCK with `data.max_line_qty` (the most this line may hold in total now, capped at "
    "`CART_STOCK_DISPLAY_MAX` = 10: never exact stock) and `data.current_line_qty` (what it holds now; 0 = new). Two "
    "lines sharing an ingredient are judged together by GET /cart and checkout, not here. Checkout's hold decides."
)
ADD_NOTES = (
    "**Concurrency:** ONE statement `INSERT ... ON CONFLICT (cart_id, variant_id) DO UPDATE SET qty = LEAST(qty + "
    "EXCLUDED.qty, cap)` under the cart row lock: concurrent adds sum exactly and never pass the cap."
)


def _service(request: Request, uow: UnitOfWork) -> CartService:
    return CartService(uow, request.state.container)


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def guest_owner(token: Annotated[str | None, Header(alias=GUEST_HEADER)] = None) -> Owner:
    """The guest cart owner from the header. SAFETY: never read from the query string."""
    if not token:
        raise UnauthorizedError(f"Send the guest cart token in the {GUEST_HEADER} header.")
    if not 20 <= len(token) <= 100:
        raise NotFoundError("Cart not found")
    return Owner.guest(token)


GuestOwner = Annotated[Owner, Depends(guest_owner)]


async def coupon_customer(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(customer_bearer)]
) -> Principal:
    """
    Coupons need a signed-in customer. Without a customer token (a guest) the answer is a FIXED 401 LOGIN_REQUIRED,
    decided before the body is read: no coupon lookup, no throttle counter, so it cannot reveal whether a code exists.
    """
    if credentials is None:
        raise LoginRequiredError()
    return await get_current_customer(request, credentials)


CouponCustomer = Annotated[Principal, Depends(coupon_customer)]


# ---------------------------------------------------------------------------------------------- customer cart
@router.get(
    "/cart",
    tags=[CART_TAG],
    summary="My cart",
    description=describe(
        "The caller's ACTIVE cart, PRICED: lines with availability and the full breakdown (`pricing`): line "
        "discounts, GST per line (CGST + SGST intra-state, IGST inter-state), packaging and delivery fees as their "
        "own GST lines, totals in integer paise, and the attached coupon re-evaluated (`applicable` + masked reason).",
        who=WHO,
        rules="Never fails because of a blocking issue: `pricing.blocking_issues` lists MIN_ORDER (with "
        "`shortfall_paise`), UNAVAILABLE_ITEM (excluded from totals), OUTLET_CLOSED, NOT_SERVICEABLE, NO_ADDRESS "
        "(delivery fee 0, `totals_complete=false`) and TAX_CONFIG_MISSING; `checkout_ready` is true only without "
        "any. 8c-3b: OUT_OF_STOCK (lines the outlet cannot make in that quantity now, every line's needs summed; "
        "excluded from totals); a MIN_ORDER those excluded lines would have covered carries `caused_by: OUT_OF_STOCK` "
        "(do not tell the customer to add more). Issues are listed in a FIXED order: CART_EMPTY, NO_ADDRESS, "
        "NOT_SERVICEABLE, OUTLET_CLOSED, TAX_CONFIG_MISSING, UNAVAILABLE_ITEM, OUT_OF_STOCK, MIN_ORDER. "
        "`address_id` (optional, must be yours: 404 otherwise); without it your default address is used.",
        notes="**Source of truth:** Postgres on every call (never a price cache). **Queries:** a fixed <= 6 "
        "whatever the number of lines. **pricing_hash:** a staleness check only; checkout always recomputes.",
    ),
    operation_id="customer_cart_get",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_cart(
    request: Request,
    principal: CurrentCustomer,
    uow: Uow,
    address_id: Annotated[uuid.UUID | None, Query(description="One of your addresses")] = None,
) -> dict[str, Any]:
    """My cart."""
    view = await _service(request, uow).view(Owner.customer(principal.subject_id), address_id=address_id)
    return ok(CartOut.dump(view))


@router.post(
    "/cart/items",
    tags=[CART_TAG],
    summary="Add an item",
    description=describe(
        "Adds a variant to my cart (created on the first add).", who=WHO, rules=ADD_RULES, notes=ADD_NOTES
    ),
    operation_id="customer_cart_add_item",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, *ADD_ERRORS, *COMMON),
)
async def add_item(body: AddItemRequest, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Add an item."""
    view = await _service(request, uow).add_item(
        Owner.customer(principal.subject_id),
        outlet_id=body.outlet_id,
        variant_id=body.variant_id,
        qty=body.qty,
        replace_cart=body.replace_cart,
    )
    return ok(CartOut.dump(view))


@router.patch(
    "/cart/items/{variant_id}",
    tags=[CART_TAG],
    summary="Set a line's quantity",
    description=describe(
        "Sets the quantity of one line.",
        who=WHO,
        rules="Send the cart `version` you last saw: a stale version -> 409 STALE_VERSION (reload and retry).",
    ),
    operation_id="customer_cart_set_qty",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, E.STALE_VERSION, E.OUT_OF_STOCK, E.NOT_FOUND, *COMMON),
)
async def set_qty(
    variant_id: uuid.UUID, body: SetQtyRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Set a quantity."""
    view = await _service(request, uow).set_qty(
        Owner.customer(principal.subject_id), variant_id=variant_id, qty=body.qty, version=body.version
    )
    return ok(CartOut.dump(view))


@router.delete(
    "/cart/items/{variant_id}",
    tags=[CART_TAG],
    summary="Remove a line",
    description=describe("Removes one line; an emptied cart is no longer bound to an outlet.", who=WHO),
    operation_id="customer_cart_remove_item",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def remove_item(variant_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Remove a line."""
    view = await _service(request, uow).remove_item(Owner.customer(principal.subject_id), variant_id=variant_id)
    return ok(CartOut.dump(view))


@router.delete(
    "/cart",
    tags=[CART_TAG],
    summary="Empty my cart",
    description=describe("Removes every line, the outlet binding and the coupon.", who=WHO),
    operation_id="customer_cart_clear",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, E.RATE_LIMITED),
)
async def clear_cart(request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Empty my cart."""
    return ok(CartOut.dump(await _service(request, uow).clear(Owner.customer(principal.subject_id))))


@router.put(
    "/cart/coupon",
    tags=[CART_TAG],
    summary="Apply a coupon to my cart",
    description=describe(
        "Validates the code against the cart's available lines with the SAME pipeline as `POST /coupons/validate`; "
        "on success only the coupon REFERENCE is stored (nothing is reserved: checkout reserves).",
        who=WHO,
        rules="Always 200 with the same shape. Unknown, inactive, not-yet-valid, not-allowlisted and wrong-outlet "
        "codes all answer `COUPON_INVALID` (masked); failed CODES count towards the SAME lockout as validate (429 "
        "COUPON_VALIDATION_LOCKED); cart reasons (`MIN_ORDER` with `shortfall_paise`, `NO_ELIGIBLE_ITEMS`) are "
        "specific and do not count. Strict now: attached only if it applies; a rejection keeps the attached coupon; "
        "a success replaces it (one coupon per cart) and bumps the version; the same coupon again is a no-op. "
        "Without a customer token (guests): fixed 401 LOGIN_REQUIRED. Empty cart -> 422 CART_EMPTY.",
        notes="**Locks:** evaluate + attach in ONE transaction holding the cart row FOR UPDATE. **Advisory:** "
        "checkout's reserve is authoritative; a later re-evaluation can mark the coupon `applicable: false`.",
    ),
    operation_id="customer_cart_apply_coupon",
    response_model=Envelope[CouponApplyOut],
    responses=responses_for(*AUTH, E.LOGIN_REQUIRED, E.CART_EMPTY, E.COUPON_VALIDATION_LOCKED, E.NOT_FOUND, *COMMON),
)
async def apply_coupon(
    principal: CouponCustomer, request: Request, uow: Uow, body: ApplyCouponRequest
) -> dict[str, Any]:
    """Apply a coupon."""
    result = await _service(request, uow).apply_coupon(principal.subject_id, code=body.code, ip=_ip(request))
    return ok(CouponApplyOut.model_validate(result).model_dump(mode="json"))


@router.delete(
    "/cart/coupon",
    tags=[CART_TAG],
    summary="Remove the coupon from my cart",
    description=describe("Detaches the coupon reference (idempotent).", who=WHO),
    operation_id="customer_cart_remove_coupon",
    response_model=Envelope[CartOut],
    responses=responses_for(*AUTH, E.RATE_LIMITED),
)
async def remove_coupon(request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Remove the coupon."""
    return ok(CartOut.dump(await _service(request, uow).remove_coupon(principal.subject_id)))


@router.post(
    "/cart/merge",
    tags=[CART_TAG],
    summary="Merge my guest cart after login",
    description=describe(
        "Folds the guest cart (token in `X-Guest-Cart`) into my cart.",
        who=WHO + ", holding the guest token",
        rules="My cart empty -> it adopts the guest cart. Same outlet -> quantities add up (caps apply). Different "
        "outlet -> my cart is kept and `skipped_outlet_mismatch` reports the guest lines. Coupon: mine is kept; the "
        "guest's is adopted only if I have none. The guest token is dead afterwards. **Idempotent:** a repeat call "
        "by me returns the same report; anyone else gets 404.",
        notes="**Locks:** customer row -> both carts in id order (two concurrent merges merge once).",
    ),
    operation_id="customer_cart_merge",
    response_model=Envelope[MergeOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, *COMMON),
)
async def merge(request: Request, principal: CurrentCustomer, uow: Uow, guest: GuestOwner) -> dict[str, Any]:
    """Merge a guest cart."""
    token = request.headers[GUEST_HEADER]
    report, view = await _service(request, uow).merge(principal.subject_id, token)
    return ok({"report": report, "cart": CartOut.dump(view)}, message="Carts merged")


# ---------------------------------------------------------------------------------------------- guest cart
@router.post(
    "/guest-cart",
    tags=[GUEST_TAG],
    status_code=status.HTTP_201_CREATED,
    summary="Create a guest cart",
    description=describe(
        "Creates an empty guest cart and returns its token ONCE. Send it as `X-Guest-Cart` on every guest-cart "
        "call, and to `/cart/merge` after logging in.",
        who="Anyone",
        rules="Limited per IP: `GUEST_CART_CREATE_PER_MINUTE` (10) and `GUEST_CART_CREATE_PER_DAY` (200) -> 429. "
        "Expires 7 days after its last change.",
        side_effects="Only sha256(token) is stored.",
    ),
    operation_id="customer_guest_cart_create",
    response_model=Envelope[GuestCartCreatedOut],
    responses=responses_for(*COMMON),
)
async def create_guest_cart(request: Request, uow: Uow) -> dict[str, Any]:
    """Create a guest cart."""
    token, view = await _service(request, uow).create_guest(_ip(request))
    return ok({"guest_token": token, "cart": CartOut.dump(view)}, message="Guest cart created")


@router.get(
    "/guest-cart",
    tags=[GUEST_TAG],
    summary="The guest cart",
    description=describe(
        "Lines with availability and the priced breakdown (no address and no coupon for guests: `NO_ADDRESS`, "
        "delivery fee 0, `totals_complete=false`).",
        who=WHO_GUEST,
        notes=GUEST_NOTE,
    ),
    operation_id="customer_guest_cart_get",
    response_model=Envelope[CartOut],
    responses=responses_for(E.UNAUTHORIZED, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_guest_cart(request: Request, uow: Uow, guest: GuestOwner) -> dict[str, Any]:
    """The guest cart."""
    view = await _service(request, uow).view(guest)  # statement (1) finds the ACTIVE cart: no separate existence check
    if view.cart is None:  # a guest without a live cart is a 404, not an empty cart
        raise NotFoundError("Cart not found")
    return ok(CartOut.dump(view))


@router.post(
    "/guest-cart/items",
    tags=[GUEST_TAG],
    summary="Add an item to the guest cart",
    description=describe("Adds a variant.", who=WHO_GUEST, rules=ADD_RULES, notes=ADD_NOTES + " " + GUEST_NOTE),
    operation_id="customer_guest_cart_add_item",
    response_model=Envelope[CartOut],
    responses=responses_for(E.UNAUTHORIZED, *ADD_ERRORS, *COMMON),
)
async def guest_add_item(body: AddItemRequest, request: Request, uow: Uow, guest: GuestOwner) -> dict[str, Any]:
    """Add an item (guest)."""
    view = await _service(request, uow).add_item(
        guest, outlet_id=body.outlet_id, variant_id=body.variant_id, qty=body.qty, replace_cart=body.replace_cart
    )
    return ok(CartOut.dump(view))


@router.patch(
    "/guest-cart/items/{variant_id}",
    tags=[GUEST_TAG],
    summary="Set a guest-cart line's quantity",
    description=describe("Optimistic version like `/cart`.", who=WHO_GUEST, notes=GUEST_NOTE),
    operation_id="customer_guest_cart_set_qty",
    response_model=Envelope[CartOut],
    responses=responses_for(E.UNAUTHORIZED, E.STALE_VERSION, E.OUT_OF_STOCK, E.NOT_FOUND, *COMMON),
)
async def guest_set_qty(
    variant_id: uuid.UUID, body: SetQtyRequest, request: Request, uow: Uow, guest: GuestOwner
) -> dict[str, Any]:
    """Set a quantity (guest)."""
    view = await _service(request, uow).set_qty(guest, variant_id=variant_id, qty=body.qty, version=body.version)
    return ok(CartOut.dump(view))


@router.delete(
    "/guest-cart/items/{variant_id}",
    tags=[GUEST_TAG],
    summary="Remove a guest-cart line",
    description=describe("Removes one line.", who=WHO_GUEST, notes=GUEST_NOTE),
    operation_id="customer_guest_cart_remove_item",
    response_model=Envelope[CartOut],
    responses=responses_for(E.UNAUTHORIZED, E.NOT_FOUND, E.RATE_LIMITED),
)
async def guest_remove_item(variant_id: uuid.UUID, request: Request, uow: Uow, guest: GuestOwner) -> dict[str, Any]:
    """Remove a line (guest)."""
    return ok(CartOut.dump(await _service(request, uow).remove_item(guest, variant_id=variant_id)))


@router.put(
    "/guest-cart/coupon",
    tags=[GUEST_TAG],
    summary="Coupons need a login",
    description=describe(
        "Guests cannot apply coupons: always 401 LOGIN_REQUIRED, whatever the code or token.",
        who="Anyone",
        rules="The body is not read: no coupon lookup, no throttle counter, 0 queries (cannot reveal whether a "
        "code exists). Log in, merge the guest cart (`POST /cart/merge`), then `PUT /cart/coupon`.",
    ),
    operation_id="customer_guest_cart_apply_coupon",
    responses=responses_for(E.LOGIN_REQUIRED, E.RATE_LIMITED),
)
async def guest_apply_coupon() -> dict[str, Any]:
    """Coupons need a login."""
    raise LoginRequiredError()


@router.delete(
    "/guest-cart",
    tags=[GUEST_TAG],
    summary="Empty the guest cart",
    description=describe("Removes every line.", who=WHO_GUEST, notes=GUEST_NOTE),
    operation_id="customer_guest_cart_clear",
    response_model=Envelope[CartOut],
    responses=responses_for(E.UNAUTHORIZED, E.NOT_FOUND, E.RATE_LIMITED),
)
async def guest_clear(request: Request, uow: Uow, guest: GuestOwner) -> dict[str, Any]:
    """Empty the guest cart."""
    service = _service(request, uow)
    if not await service.has_live_cart(guest):
        raise NotFoundError("Cart not found")
    return ok(CartOut.dump(await service.clear(guest)))
