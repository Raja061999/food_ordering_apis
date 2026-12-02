"""
PURPOSE:    Customer authentication endpoints under /api/v1/customer/auth.
LAYER:      modules / auth (HTTP)
DEPENDS ON: modules.auth.dependencies, schemas, CustomerAuthService
USED BY:    app.api.customer_app

Rate limiting: every path here contains an auth segment (register, otp, login, refresh, forgot-password,
reset-password), so the strict `auth` group applies per IP and fails CLOSED when Redis is down; OTP sends are also
throttled per destination and logins are locked per identifier.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, status

from app.common.static_data.error_codes import ErrorCode as E
from app.core.middleware.errors import responses_for
from app.core.responses import Envelope, ok
from app.modules.auth.dependencies import CurrentCustomer, CustomerAuth, device_info
from app.modules.auth.schemas import (
    ChangePasswordRequest,
    CustomerOut,
    ForgotPasswordRequest,
    LoginRequest,
    OtpDispatchOut,
    OtpLoginRequest,
    OtpRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenPairOut,
    VerifyRegistrationRequest,
)

router = APIRouter(prefix="/auth", tags=["Customer - Auth"])

TOKEN_ERRORS = (E.UNAUTHORIZED, E.TOKEN_INVALID, E.TOKEN_EXPIRED, E.TOKEN_REVOKED, E.WRONG_AUDIENCE)
OTP_ERRORS = (E.OTP_INVALID, E.OTP_EXPIRED, E.OTP_ATTEMPTS_EXCEEDED)
COMMON = (E.VALIDATION_ERROR, E.RATE_LIMITED, E.SERVICE_UNAVAILABLE)


@router.post(
    "/register",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Register with phone (sends SMS OTP)",
    description=(
        "Creates a PENDING customer and sends a 6-digit REGISTER code by SMS. "
        "Complete with `/auth/register/verify`.\n\n"
        "**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** a verified phone cannot register again (409). Re-registering a still-pending phone updates the "
        "details and re-sends the code. Email (optional) must be unique. Password is optional (OTP-only accounts).\n\n"
        "**Throttling:** one code per 30 s and 5 per hour per phone (429 + Retry-After), plus the `auth` IP limit.\n\n"
        "**Side effects:** OTP stored as HMAC (never plaintext), delivered after commit via the SMS "
        "`NotificationSenderCreator` (Factory Method).\n\n**Concurrency:** duplicate sign-ups lose on a unique index."
    ),
    operation_id="customer_auth_register",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(E.CONFLICT, *COMMON),
)
async def register(body: RegisterRequest, service: CustomerAuth) -> dict[str, Any]:
    """Start registration."""
    dispatch = await service.register(phone=body.phone, name=body.name, email=body.email, password=body.password)
    return ok(OtpDispatchOut.dump(dispatch), message="Verification code sent")


@router.post(
    "/register/verify",
    summary="Verify the registration OTP and log in",
    description=(
        "Verifies the REGISTER code, activates the account and returns an access + refresh token pair.\n\n"
        "**Who can call:** anyone holding the code. **Required permission:** none.\n\n"
        "**Rules:** max 5 wrong attempts per code (then it is burned: 429 OTP_ATTEMPTS_EXCEEDED); codes expire "
        "after 5 minutes. Wrong attempts are counted under a row lock (`SELECT ... FOR UPDATE`).\n\n"
        "**Side effects:** creates a session family (`auth_sessions`)."
    ),
    operation_id="customer_auth_register_verify",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(*OTP_ERRORS, *COMMON),
)
async def verify_registration(
    body: VerifyRegistrationRequest, request: Request, service: CustomerAuth
) -> dict[str, Any]:
    """Complete registration."""
    pair = await service.verify_registration(
        phone=body.phone, code=body.code, device=device_info(request, body.device_name)
    )
    return ok(TokenPairOut.dump(pair), message="Registration complete")


@router.post(
    "/otp/request",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request a login OTP by SMS",
    description=(
        "Sends a LOGIN code if an active account exists for the phone.\n\n"
        "**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** the response is identical whether or not the account exists (no enumeration). Throttled per "
        "phone (30 s cooldown, 5/hour) before the account lookup, so unknown numbers are throttled the same way."
    ),
    operation_id="customer_auth_otp_request",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(*COMMON),
)
async def request_login_otp(body: OtpRequest, service: CustomerAuth) -> dict[str, Any]:
    """Send a login code."""
    dispatch = await service.request_login_otp(phone=body.phone)
    return ok(OtpDispatchOut.dump(dispatch), message="If the number is registered, a code has been sent")


@router.post(
    "/login",
    summary="Log in with phone/email + password",
    description=(
        "Returns an access token (15 min) and a single-use refresh token (30 days).\n\n"
        "**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** generic 401 INVALID_CREDENTIALS for unknown account or wrong password (constant-time: unknown "
        "accounts still cost one Argon2id verify). 5 failures in 15 min lock the identifier for 15 min (423 + "
        "Retry-After). Unverified accounts get 403 ACCOUNT_NOT_VERIFIED, disabled ones 403 ACCOUNT_DISABLED (only "
        "after a correct password).\n\n"
        "**Side effects:** session row; `security` log `security.login_failed` / `security.account_locked`."
    ),
    operation_id="customer_auth_login",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(
        E.INVALID_CREDENTIALS, E.ACCOUNT_NOT_VERIFIED, E.ACCOUNT_DISABLED, E.ACCOUNT_LOCKED, *COMMON
    ),
)
async def login(body: LoginRequest, request: Request, service: CustomerAuth) -> dict[str, Any]:
    """Password login."""
    pair = await service.login_with_password(
        identifier=body.identifier, password=body.password, device=device_info(request, body.device_name)
    )
    return ok(TokenPairOut.dump(pair), message="Logged in")


@router.post(
    "/login/otp",
    summary="Log in with an SMS OTP",
    description=(
        "Exchanges a LOGIN code (from `/auth/otp/request`) for a token pair.\n\n"
        "**Who can call:** anyone holding the code. **Required permission:** none.\n\n"
        "**Rules:** 5 attempts per code, 5-minute expiry, codes throttled per phone."
    ),
    operation_id="customer_auth_login_otp",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(*OTP_ERRORS, E.ACCOUNT_NOT_VERIFIED, E.ACCOUNT_DISABLED, *COMMON),
)
async def login_otp(body: OtpLoginRequest, request: Request, service: CustomerAuth) -> dict[str, Any]:
    """OTP login."""
    pair = await service.login_with_otp(phone=body.phone, code=body.code, device=device_info(request, body.device_name))
    return ok(TokenPairOut.dump(pair), message="Logged in")


@router.post(
    "/refresh",
    summary="Rotate the refresh token",
    description=(
        "Consumes the refresh token and returns a NEW access + refresh pair (rotation).\n\n"
        "**Who can call:** holder of a customer refresh token. **Required permission:** none.\n\n"
        "**Rules (reuse detection):** each refresh token works once. Presenting an already-used token again "
        "revokes the WHOLE session family (401 REFRESH_TOKEN_REUSED, `security.refresh_token_reused`). Exception: "
        "within 5 s of its rotation (two tabs refreshing at once) the loser gets 409 REFRESH_TOKEN_ROTATED and "
        "nothing is revoked; retry with the newest token.\n\n"
        "**Concurrency:** atomic `UPDATE ... WHERE used_at IS NULL RETURNING`: exactly one concurrent caller wins."
    ),
    operation_id="customer_auth_refresh",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(
        E.TOKEN_INVALID,
        E.TOKEN_EXPIRED,
        E.TOKEN_REVOKED,
        E.REFRESH_TOKEN_REUSED,
        E.WRONG_AUDIENCE,
        E.REFRESH_TOKEN_ROTATED,
        *COMMON,
    ),
)
async def refresh(body: RefreshRequest, request: Request, service: CustomerAuth) -> dict[str, Any]:
    """Rotate tokens."""
    pair = await service.refresh(refresh_token=body.refresh_token, device=device_info(request))
    return ok(TokenPairOut.dump(pair), message="Token refreshed")


@router.post(
    "/logout",
    summary="Log out this session",
    description=(
        "Revokes the current session family and blacklists the presented access token until it expires.\n\n"
        "**Who can call:** an authenticated customer. **Required permission:** none (own session only).\n\n"
        "**Side effects:** `auth_sessions.revoked_at` set (Postgres, source of truth), then Redis: `jti` blacklist "
        "and session-revoked keys (TTL = remaining token lifetime). The refresh token of this session stops working."
    ),
    operation_id="customer_auth_logout",
    response_model=Envelope[None],
    responses=responses_for(*TOKEN_ERRORS, E.RATE_LIMITED),
)
async def logout(principal: CurrentCustomer, service: CustomerAuth) -> dict[str, Any]:
    """End the current session."""
    await service.logout(principal)
    return ok(message="Logged out")


@router.post(
    "/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request a password-reset code",
    description=(
        "Sends a RESET_PASSWORD code by SMS (phone identifier) or email (email identifier).\n\n"
        "**Who can call:** anyone. **Required permission:** none.\n\n"
        "**Rules:** identical response whether or not the account exists; throttled per destination."
    ),
    operation_id="customer_auth_forgot_password",
    response_model=Envelope[OtpDispatchOut],
    responses=responses_for(*COMMON),
)
async def forgot_password(body: ForgotPasswordRequest, service: CustomerAuth) -> dict[str, Any]:
    """Send a reset code."""
    dispatch = await service.forgot_password(identifier=body.identifier)
    return ok(OtpDispatchOut.dump(dispatch), message="If the account exists, a code has been sent")


@router.post(
    "/reset-password",
    summary="Reset the password with a code",
    description=(
        "Sets a new password using the RESET_PASSWORD code.\n\n"
        "**Who can call:** anyone holding the code. **Required permission:** none.\n\n"
        "**Side effects:** bumps `token_version` and revokes EVERY session (all devices must log in again)."
    ),
    operation_id="customer_auth_reset_password",
    response_model=Envelope[None],
    responses=responses_for(*OTP_ERRORS, *COMMON),
)
async def reset_password(body: ResetPasswordRequest, service: CustomerAuth) -> dict[str, Any]:
    """Reset password."""
    await service.reset_password(identifier=body.identifier, code=body.code, new_password=body.new_password)
    return ok(message="Password updated. Please log in again.")


@router.post(
    "/change-password",
    summary="Change password (logged in)",
    description=(
        "Changes the password after checking the current one.\n\n"
        "**Who can call:** an authenticated customer. **Required permission:** none.\n\n"
        "**Side effects:** bumps `token_version`, revokes every session (other devices are logged out) and returns "
        "a fresh token pair for this device."
    ),
    operation_id="customer_auth_change_password",
    response_model=Envelope[TokenPairOut],
    responses=responses_for(*TOKEN_ERRORS, E.INVALID_CREDENTIALS, *COMMON),
)
async def change_password(
    body: ChangePasswordRequest, request: Request, principal: CurrentCustomer, service: CustomerAuth
) -> dict[str, Any]:
    """Change password."""
    pair = await service.change_password(
        principal,
        current_password=body.current_password,
        new_password=body.new_password,
        device=device_info(request, body.device_name),
    )
    return ok(TokenPairOut.dump(pair), message="Password changed")


@router.get(
    "/me",
    summary="Current customer",
    description=(
        "Returns the authenticated customer's account.\n\n"
        "**Who can call:** an authenticated customer (aud=customer). Admin tokens are rejected "
        "(401 WRONG_AUDIENCE). **Required permission:** none.\n\n"
        "**Cache:** token_version/status come from the Redis principal cache; Postgres only on a miss."
    ),
    operation_id="customer_auth_me",
    response_model=Envelope[CustomerOut],
    responses=responses_for(*TOKEN_ERRORS, E.NOT_FOUND, E.RATE_LIMITED),
)
async def me(principal: CurrentCustomer, service: CustomerAuth) -> dict[str, Any]:
    """Who am I."""
    customer = await service.me(principal)
    return ok(CustomerOut.model_validate(customer).model_dump(mode="json"))
