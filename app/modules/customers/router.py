"""
PURPOSE:    Customer profile and delivery-address endpoints (customer surface, /api/v1/customer).
LAYER:      modules / customers (HTTP)
DEPENDS ON: modules.customers (services, schemas), modules.auth.dependencies, api.docs, api.cache_control
USED BY:    app.api.customer_app

RULES: every route needs a customer token; responses carry `Cache-Control: no-store`; another customer's address id
       answers 404 (never 403: no oracle for which ids exist).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status

from app.api.docs import describe
from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.core.uow import UnitOfWork
from app.modules.auth.dependencies import CurrentCustomer, device_info, get_request_uow
from app.modules.auth.schemas import OtpDispatchOut, TokenPairOut
from app.modules.customers.address_service import AddressService
from app.modules.customers.profile_service import ProfileService
from app.modules.customers.schemas import (
    AddressCreateRequest,
    AddressOut,
    AddressUpdateRequest,
    ContactChangeConfirmRequest,
    ContactChangeRequest,
    DeleteAccountRequest,
    ProfileOut,
    ProfileUpdateRequest,
    ServiceabilityOut,
    ZoneOut,
)

router = APIRouter()  # Cache-Control: no-store comes from NoStoreMiddleware (customer_app), errors included
Uow = Annotated[UnitOfWork, Depends(get_request_uow)]
AUTH = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
COMMON = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)
OTP = (E.OTP_INVALID, E.OTP_EXPIRED, E.OTP_ATTEMPTS_EXCEEDED)
PROFILE_TAG, ADDRESS_TAG = "Customer - Profile", "Customer - Addresses"
WHO = "A logged-in customer (own data only)"


def _profile(request: Request, uow: UnitOfWork) -> ProfileService:
    return ProfileService(uow, request.state.container)


def _addresses(request: Request, uow: UnitOfWork) -> AddressService:
    return AddressService(uow, request.state.container.settings)


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


# ---------------------------------------------------------------------------------------------- profile
@router.get(
    "/profile",
    tags=[PROFILE_TAG],
    summary="My profile",
    description=describe("Name, phone, email, diet preference and allergens of the caller.", who=WHO),
    operation_id="customer_profile_get",
    response_model=Envelope[ProfileOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_profile(request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """My profile."""
    customer = await _profile(request, uow).get(principal)
    return ok(ProfileOut.model_validate(customer).model_dump(mode="json"))


@router.patch(
    "/profile",
    tags=[PROFILE_TAG],
    summary="Update my profile",
    description=describe(
        "Partial update of name, diet preference and allergens.",
        who=WHO,
        rules="Phone and email are NOT accepted here (unknown fields are rejected): they change only through the "
        "contact-change flow, which proves control of the new contact with an OTP.",
    ),
    operation_id="customer_profile_update",
    response_model=Envelope[ProfileOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, *COMMON),
)
async def update_profile(
    body: ProfileUpdateRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Update my profile."""
    customer = await _profile(request, uow).update(principal, body.model_dump(exclude_unset=True))
    return ok(ProfileOut.model_validate(customer).model_dump(mode="json"), message="Profile updated")


@router.post(
    "/profile/contact-change",
    tags=[PROFILE_TAG],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a phone / email change (code to the NEW contact)",
    description=describe(
        "Sends a CHANGE_CONTACT code to the new phone (SMS) or email. Confirm with `/profile/contact-change/confirm`.",
        who=WHO,
        rules="The answer is identical whether or not the new contact is already registered (no enumeration); "
        "that is decided at confirm time. Throttled per destination and per customer (429 + Retry-After).",
        side_effects="An OTP (HMAC-bound to purpose + destination + this customer) is stored and sent after commit.",
    ),
    operation_id="customer_profile_contact_change",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(*AUTH, *COMMON),
)
async def contact_change(
    body: ContactChangeRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Start a contact change."""
    dispatch = await _profile(request, uow).request_contact_change(principal, body.channel, body.value)
    return ok(OtpDispatchOut.dump(dispatch), message="Verification code sent")


@router.post(
    "/profile/contact-change/confirm",
    tags=[PROFILE_TAG],
    summary="Confirm a phone / email change",
    description=describe(
        "Verifies the code sent to the new contact and switches to it.",
        who=WHO,
        rules="409 CONFLICT if the contact belongs to another account (decided only now, after the OTP).",
        side_effects="Every OTHER session is revoked (token_version bump); this device gets a fresh token pair. "
        "Security log `security.contact_changed` (masked).",
    ),
    operation_id="customer_profile_contact_change_confirm",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(*AUTH, *OTP, E.CONFLICT, E.NOT_FOUND, *COMMON),
)
async def contact_change_confirm(
    body: ContactChangeConfirmRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Confirm a contact change."""
    pair = await _profile(request, uow).confirm_contact_change(
        principal, body.channel, body.value, body.code, device_info(request, body.device_name)
    )
    return ok(TokenPairOut.dump(pair), message="Contact updated")


@router.post(
    "/profile/reauth-otp",
    tags=[PROFILE_TAG],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Send a re-authentication code (for account deletion)",
    description=describe(
        "Sends a REAUTH code to the account's phone, for customers deleting their account without a password.",
        who=WHO,
        rules="Throttled per phone (429 + Retry-After).",
    ),
    operation_id="customer_profile_reauth_otp",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, *COMMON),
)
async def reauth_otp(request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Send a re-authentication code."""
    dispatch = await _profile(request, uow).request_reauth_otp(principal)
    return ok(OtpDispatchOut.dump(dispatch), message="Verification code sent")


@router.delete(
    "/profile",
    tags=[PROFILE_TAG],
    summary="Delete my account",
    description=describe(
        "Deletes the account after RE-AUTHENTICATION in this request: the current `password` or a fresh `otp_code` "
        "(from `/profile/reauth-otp`). An access token alone is not enough.",
        who=WHO,
        rules="409 ACCOUNT_DELETION_BLOCKED with open orders or a wallet balance. Wrong password -> 401 "
        "REAUTH_REQUIRED.",
        side_effects="Phone and email are freed for new sign-ups, but a keyed-HMAC tombstone of each is kept so "
        "per-user coupon limits / first-order offers cannot be reset by re-registering. Carts deleted, addresses "
        "soft-deleted, every session revoked. Security log `security.account_deleted`.",
        notes="**Locks:** customer row -> carts (id order) -> addresses.",
    ),
    operation_id="customer_profile_delete",
    response_model=Envelope[None],
    responses=responses_for(*AUTH, *OTP, E.REAUTH_REQUIRED, E.ACCOUNT_DELETION_BLOCKED, E.NOT_FOUND, *COMMON),
)
async def delete_account(
    body: DeleteAccountRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Delete my account."""
    await _profile(request, uow).delete_account(
        principal, password=body.password, otp_code=body.otp_code, ip=_ip(request)
    )
    return ok(message="Account deleted")


# ---------------------------------------------------------------------------------------------- addresses
@router.get(
    "/addresses",
    tags=[ADDRESS_TAG],
    summary="My addresses",
    description=describe("Live addresses, the default first, then newest first (at most 10).", who=WHO),
    operation_id="customer_addresses_list",
    response_model=Envelope[list[AddressOut]],
    responses=responses_for(*AUTH, E.RATE_LIMITED),
)
async def list_addresses(request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """My addresses."""
    rows = await _addresses(request, uow).list_for(principal.subject_id)
    return ok([AddressOut.model_validate(r).model_dump(mode="json") for r in rows])


@router.post(
    "/addresses",
    tags=[ADDRESS_TAG],
    status_code=status.HTTP_201_CREATED,
    summary="Add an address",
    description=describe(
        "Adds a delivery address (state = GST state code, used for intra/inter-state GST).",
        who=WHO,
        rules="At most `ADDRESS_MAX_PER_CUSTOMER` (10) -> 409 ADDRESS_LIMIT_REACHED. The first address becomes the "
        "default; `is_default=true` moves the default here.",
        notes="**Concurrency:** under the customer-row lock (cap and default stay exact under concurrent calls). "
        "**PII:** never logged.",
    ),
    operation_id="customer_addresses_create",
    response_model=Envelope[AddressOut],
    responses=responses_for(*AUTH, E.ADDRESS_LIMIT_REACHED, *COMMON),
)
async def create_address(
    body: AddressCreateRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Add an address."""
    row = await _addresses(request, uow).create(principal.subject_id, body.model_dump())
    return ok(AddressOut.model_validate(row).model_dump(mode="json"), message="Address added")


@router.get(
    "/addresses/{address_id}",
    tags=[ADDRESS_TAG],
    summary="One of my addresses",
    description=describe("One address.", who=WHO, rules="Another customer's address id -> 404."),
    operation_id="customer_addresses_get",
    response_model=Envelope[AddressOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def get_address(address_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """One address."""
    row = await _addresses(request, uow).get(principal.subject_id, address_id)
    return ok(AddressOut.model_validate(row).model_dump(mode="json"))


@router.patch(
    "/addresses/{address_id}",
    tags=[ADDRESS_TAG],
    summary="Update an address",
    description=describe(
        "Partial update.", who=WHO, rules="`is_default` is not accepted here: use POST /addresses/{id}/default."
    ),
    operation_id="customer_addresses_update",
    response_model=Envelope[AddressOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, *COMMON),
)
async def update_address(
    address_id: uuid.UUID, body: AddressUpdateRequest, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Update an address."""
    row = await _addresses(request, uow).update(principal.subject_id, address_id, body.model_dump(exclude_unset=True))
    return ok(AddressOut.model_validate(row).model_dump(mode="json"), message="Address updated")


@router.post(
    "/addresses/{address_id}/default",
    tags=[ADDRESS_TAG],
    summary="Make this my default address",
    description=describe(
        "Moves the default to this address.",
        who=WHO,
        notes="**Concurrency:** two statements (unset the old default, set this one) in ONE transaction under the "
        "customer-row lock; the partial unique index guarantees one default.",
    ),
    operation_id="customer_addresses_set_default",
    response_model=Envelope[AddressOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def set_default(address_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow) -> dict[str, Any]:
    """Set the default address."""
    row = await _addresses(request, uow).set_default(principal.subject_id, address_id)
    return ok(AddressOut.model_validate(row).model_dump(mode="json"), message="Default address updated")


@router.delete(
    "/addresses/{address_id}",
    tags=[ADDRESS_TAG],
    summary="Delete an address",
    description=describe(
        "Soft-deletes the address.",
        who=WHO,
        side_effects="Deleting the default promotes the most recently created remaining address (same transaction).",
    ),
    operation_id="customer_addresses_delete",
    response_model=Envelope[dict[str, Any]],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def delete_address(
    address_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Delete an address."""
    promoted = await _addresses(request, uow).delete(principal.subject_id, address_id)
    return ok({"promoted_default_id": str(promoted) if promoted else None}, message="Address deleted")


@router.get(
    "/addresses/{address_id}/serviceability",
    tags=[ADDRESS_TAG],
    summary="Which outlets deliver to this address",
    description=describe(
        "Active delivery zones covering the address point, fastest then cheapest first, with fee, minimum order and "
        "ETA.",
        who=WHO,
        notes="**Query cost:** address (PK) + one `ST_Covers` probe of the zones' GiST index "
        "(`ix_delivery_zones_area_active`).",
    ),
    operation_id="customer_addresses_serviceability",
    response_model=Envelope[ServiceabilityOut],
    responses=responses_for(*AUTH, E.NOT_FOUND, E.RATE_LIMITED),
)
async def serviceability(
    address_id: uuid.UUID, request: Request, principal: CurrentCustomer, uow: Uow
) -> dict[str, Any]:
    """Serviceability of an address."""
    zones = await _addresses(request, uow).serviceability(principal.subject_id, address_id)
    out = ServiceabilityOut(
        address_id=address_id,
        serviceable=bool(zones),
        zones=[
            ZoneOut(
                outlet_id=z.outlet.id,
                outlet_name=z.outlet.name,
                zone_name=z.zone_name,
                fee_paise=z.fee_paise,
                min_order_paise=z.min_order_paise,
                eta_minutes=z.eta_minutes,
            )
            for z in zones
        ],
    )
    return ok(out.model_dump(mode="json"))
