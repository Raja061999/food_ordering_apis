"""
PURPOSE:    Request/response schemas for the customer profile (view / update / contact change / deletion) and delivery
            addresses.
LAYER:      modules / customers (API contract)
DEPENDS ON: pydantic, static_data (allergens, diet, gst_states), auth schemas (phone / otp / device types)
USED BY:    modules.customers.router

SAFETY: every request model forbids unknown fields (mass assignment: no `is_default`-style sneaking into PATCH, no
        `email` / `phone` in the profile PATCH: those change only through the OTP contact-change flow).
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.common.static_data.allergens import Allergen
from app.common.static_data.diet import DietPreference
from app.common.static_data.gst_states import is_valid_state_code
from app.modules.auth.schemas import PHONE_PATTERN, DeviceName, OtpCode, Password

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

Text40 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]
OptionalLine = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None
Landmark = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
Pincode = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")]
StateCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{2}$")]
Lat = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False, examples=[12.9352])]
Lng = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False, examples=[77.6245])]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------------------------- profile
class ProfileOut(BaseModel):
    """The caller's profile."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str = Field(examples=["Priya Sharma"])
    phone: str = Field(examples=["+919876543201"])
    email: str | None = Field(default=None, examples=["priya@example.com"])
    diet_preference: DietPreference | None = Field(default=None, examples=["VEG"])
    allergens: list[Allergen] = Field(default_factory=list, examples=[["PEANUT"]])
    created_at: datetime


class ProfileUpdateRequest(_Request):
    """Only sent fields change. Phone / email: use the contact-change flow (OTP to the NEW contact)."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)] | None = None
    diet_preference: DietPreference | None = None
    allergens: Annotated[list[Allergen], Field(max_length=len(Allergen))] | None = None

    @field_validator("allergens")
    @classmethod
    def _unique(cls, value: list[Allergen] | None) -> list[Allergen] | None:
        return sorted(set(value)) if value is not None else None


class ContactChannel(StrEnum):
    PHONE = "phone"
    EMAIL = "email"


class ContactChangeRequest(_Request):
    """Send a CHANGE_CONTACT code to the NEW phone or email. Same answer whether or not it is already registered."""

    channel: ContactChannel
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=254)] = Field(
        examples=["+919812345678"]
    )

    @model_validator(mode="after")
    def _format(self) -> Self:
        if self.channel is ContactChannel.PHONE and not re.match(PHONE_PATTERN, self.value):
            raise ValueError("value must be an E.164 phone number")
        if self.channel is ContactChannel.EMAIL:
            if not _EMAIL_RE.match(self.value):
                raise ValueError("value must be an email address")
            self.value = self.value.lower()
        return self


class ContactChangeConfirmRequest(ContactChangeRequest):
    """Confirm with the code that was sent to the new contact."""

    code: OtpCode
    device_name: DeviceName = None


class DeleteAccountRequest(_Request):
    """Re-authentication for deletion: the current password OR a fresh REAUTH code (POST /profile/reauth-otp)."""

    password: Password | None = None
    otp_code: OtpCode | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.password is None) == (self.otp_code is None):
            raise ValueError("send exactly one of password or otp_code")
        return self


# ---------------------------------------------------------------------------------------------- addresses
def _state(value: str | None) -> str | None:
    if value is not None and not is_valid_state_code(value):
        raise ValueError("state_code is not a current GST state / UT code")
    return value


class AddressCreateRequest(_Request):
    """A new delivery address. The first address becomes the default automatically."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "label": "Home",
                    "line1": "Flat 4B, Lotus Residency",
                    "line2": "17th Main, 4th Block",
                    "landmark": "Opp. BDA complex",
                    "city": "Bengaluru",
                    "pincode": "560034",
                    "state_code": "29",
                    "lat": 12.9352,
                    "lng": 77.6245,
                    "is_default": True,
                }
            ]
        },
    )

    label: Text40
    line1: Line
    line2: OptionalLine = None
    landmark: Landmark = None
    city: City
    pincode: Pincode
    state_code: StateCode = Field(description="GST state code (e.g. 29 = Karnataka): decides intra/inter-state GST")
    lat: Lat
    lng: Lng
    is_default: bool = False

    @field_validator("state_code")
    @classmethod
    def _valid_state(cls, value: str) -> str:
        checked = _state(value)
        assert checked is not None  # noqa: S101 - required field
        return checked


class AddressUpdateRequest(_Request):
    """Partial update. `is_default` is NOT here: use POST /addresses/{id}/default."""

    label: Text40 | None = None
    line1: Line | None = None
    line2: OptionalLine = None
    landmark: Landmark = None
    city: City | None = None
    pincode: Pincode | None = None
    state_code: StateCode | None = None
    lat: Lat | None = None
    lng: Lng | None = None

    @field_validator("state_code")
    @classmethod
    def _valid_state(cls, value: str | None) -> str | None:
        return _state(value)

    @model_validator(mode="after")
    def _both_coords(self) -> Self:
        if (self.lat is None) != (self.lng is None):
            raise ValueError("send lat and lng together")
        return self


class AddressOut(BaseModel):
    """One address (owner view)."""

    id: uuid.UUID
    label: str
    line1: str
    line2: str | None
    landmark: str | None
    city: str
    pincode: str
    state_code: str
    lat: float
    lng: float
    is_default: bool
    created_at: datetime

    @classmethod
    def dump(cls, row: Any) -> dict[str, Any]:
        return cls.model_validate(row, from_attributes=True).model_dump(mode="json")


class ZoneOut(BaseModel):
    """A delivery zone covering the address."""

    outlet_id: uuid.UUID
    outlet_name: str
    zone_name: str
    fee_paise: int
    min_order_paise: int
    eta_minutes: int


class ServiceabilityOut(BaseModel):
    """Which outlets deliver to this address (fastest, then cheapest first)."""

    address_id: uuid.UUID
    serviceable: bool
    zones: list[ZoneOut]
