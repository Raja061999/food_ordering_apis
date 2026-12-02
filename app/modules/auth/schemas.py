"""
PURPOSE:    Request/response schemas for customer and admin authentication.
LAYER:      modules / auth (API contract)
DEPENDS ON: pydantic
USED BY:    modules.auth.router_customer, modules.auth.router_admin

SAFETY: every request model forbids unknown fields (mass-assignment protection) and bounds every string
        (passwords max 128 chars: Argon2 input-length DoS guard).
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator

if TYPE_CHECKING:
    from app.modules.auth.otp import OtpDispatch
    from app.modules.auth.sessions import TokenPair

PHONE_PATTERN = r"^\+[1-9]\d{7,14}$"
Phone = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=PHONE_PATTERN),
    Field(description="E.164 phone number", examples=["+919876543201"]),
]
Password = Annotated[
    str,
    StringConstraints(min_length=10, max_length=128),
    Field(description="10-128 characters", examples=["correct-horse-battery"]),
]
OtpCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^\d{4,10}$"),
    Field(description="One-time code from SMS/email", examples=["482913"]),
]
DeviceName = Annotated[
    str | None,
    StringConstraints(strip_whitespace=True, max_length=120),
    Field(default=None, description="Shown in the sessions list", examples=["Pixel 8"]),
]
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_identifier(value: str) -> str:
    value = value.strip()
    if "@" in value:
        if not _EMAIL_RE.match(value):
            raise ValueError("must be an E.164 phone number or an email address")
        return value.lower()
    if not re.match(PHONE_PATTERN, value):
        raise ValueError("must be an E.164 phone number or an email address")
    return value


Identifier = Annotated[
    str,
    StringConstraints(min_length=3, max_length=254),
    AfterValidator(_normalize_identifier),
    Field(description="Phone (E.164) or email (lower-cased)", examples=["+919876543201"]),
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- customer requests
class RegisterRequest(_Request):
    """Start registration. The account stays PENDING until the phone OTP is verified."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "phone": "+919876543201",
                    "name": "Priya Sharma",
                    "email": "priya@example.com",
                    "password": "correct-horse-battery",
                }
            ]
        },
    )

    phone: Phone
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] = Field(
        description="Display name", examples=["Priya Sharma"]
    )
    email: EmailStr | None = Field(default=None, description="Optional; enables email login and email resets")
    password: Password | None = Field(default=None, description="Optional; OTP-only accounts can set one later")

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str | None) -> str | None:
        return value.lower() if value else value


class VerifyRegistrationRequest(_Request):
    """Complete registration with the SMS code."""

    phone: Phone
    code: OtpCode
    device_name: DeviceName = None


class OtpRequest(_Request):
    """Request a login code by SMS."""

    phone: Phone


class LoginRequest(_Request):
    """Password login by phone or email."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"identifier": "+919876543201", "password": "correct-horse-battery"}]},
    )

    identifier: Identifier
    password: str = Field(min_length=1, max_length=128, description="Account password")
    device_name: DeviceName = None


class OtpLoginRequest(_Request):
    """OTP login."""

    phone: Phone
    code: OtpCode
    device_name: DeviceName = None


class RefreshRequest(_Request):
    """Exchange a refresh token. The presented token is consumed (rotation)."""

    refresh_token: str = Field(min_length=20, max_length=4096, description="Refresh token from login/refresh")


class ForgotPasswordRequest(_Request):
    """Request a reset code."""

    identifier: Identifier


class ResetPasswordRequest(_Request):
    """Set a new password with a reset code."""

    identifier: Identifier
    code: OtpCode
    new_password: Password


class ChangePasswordRequest(_Request):
    """Change password while logged in."""

    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password
    device_name: DeviceName = None


# ---------------------------------------------------------------- admin requests
class AdminLoginRequest(_Request):
    """Admin password login."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"email": "admin@example.com", "password": "correct-horse-battery"}]},
    )

    email: EmailStr = Field(description="Staff email")
    password: str = Field(min_length=1, max_length=128)
    device_name: DeviceName = None

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class AdminTwoFactorRequest(_Request):
    """Second login step when 2FA is on."""

    challenge_token: str = Field(min_length=20, max_length=4096, description="From the login response")
    code: OtpCode
    device_name: DeviceName = None


class AdminForgotPasswordRequest(_Request):
    """Request an admin reset code by email."""

    email: EmailStr

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class AcceptInviteRequest(_Request):
    """Accept an admin invite and set the first password."""

    token: str = Field(min_length=20, max_length=128, description="The `token` query parameter of the invite link")
    new_password: Password


class AdminResetPasswordRequest(_Request):
    """Reset an admin password with the emailed code."""

    email: EmailStr
    code: OtpCode
    new_password: Password

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


# ---------------------------------------------------------------- responses
class TokenPairOut(BaseModel):
    """Access + refresh tokens. Store the refresh token securely; it is single-use (rotation)."""

    access_token: str = Field(description="JWT, send as `Authorization: Bearer <token>`")
    refresh_token: str = Field(description="JWT, single use; exchange at /auth/refresh")
    token_type: str = Field(default="Bearer", examples=["Bearer"])
    expires_in: int = Field(description="Access-token lifetime in seconds", examples=[900])
    refresh_expires_in: int = Field(description="Refresh-token lifetime in seconds", examples=[2592000])
    session_id: uuid.UUID = Field(description="Session (JWT `sid`); appears in the sessions list")

    @classmethod
    def dump(cls, pair: TokenPair) -> dict[str, Any]:
        """Serialize a service-layer TokenPair."""
        return cls(
            access_token=pair.access_token,
            refresh_token=pair.refresh_token,
            expires_in=pair.expires_in,
            refresh_expires_in=pair.refresh_expires_in,
            session_id=pair.session_id,
        ).model_dump(mode="json")


class OtpDispatchOut(BaseModel):
    """A code was (or, for unknown accounts, would have been) sent."""

    sent_to: str = Field(description="Masked destination", examples=["+91*******01"])
    expires_in_s: int = Field(examples=[300])
    resend_after_s: int = Field(examples=[30])

    @classmethod
    def dump(cls, dispatch: OtpDispatch) -> dict[str, Any]:
        """Serialize a service-layer OtpDispatch."""
        return cls(
            sent_to=dispatch.sent_to, expires_in_s=dispatch.expires_in_s, resend_after_s=dispatch.resend_after_s
        ).model_dump()


class CustomerOut(BaseModel):
    """The caller's customer account."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    phone: str = Field(examples=["+919876543201"])
    email: str | None = Field(default=None, examples=["priya@example.com"])
    name: str = Field(examples=["Priya Sharma"])
    status: str = Field(examples=["ACTIVE"])
    phone_verified_at: datetime | None = None
    created_at: datetime


class AdminMeOut(BaseModel):
    """The caller's staff account."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str = Field(examples=["admin@example.com"])
    name: str = Field(examples=["Super Admin"])
    status: str = Field(examples=["ACTIVE"])
    twofa_enabled: bool
    last_login_at: datetime | None = None


class AdminLoginOut(BaseModel):
    """Either `tokens`, or `two_factor_required` with a challenge for /auth/login/2fa."""

    two_factor_required: bool = Field(examples=[False])
    tokens: TokenPairOut | None = None
    challenge_token: str | None = Field(default=None, description="Present only when two_factor_required")
    challenge_expires_in: int | None = Field(default=None, examples=[300])


class SessionOut(BaseModel):
    """One live session (device)."""

    session_id: uuid.UUID
    device_name: str | None = Field(default=None, examples=["MacBook Pro"])
    ip: str | None = Field(default=None, examples=["203.0.113.7"])
    user_agent: str | None = Field(default=None, examples=["Mozilla/5.0 ..."])
    created_at: datetime = Field(description="Login time")
    last_refreshed_at: datetime = Field(description="When the refresh token was last rotated (login time if never)")
    expires_at: datetime
    current: bool = Field(description="True for the session making this request")


class ForceLogoutOut(BaseModel):
    """Result of a force logout."""

    subject_id: uuid.UUID
    token_version: int = Field(description="New token_version; every older token is rejected", examples=[4])
