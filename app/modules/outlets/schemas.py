"""
PURPOSE:    Request/response schemas for outlets (admin) and nearby / serviceability (customer).
LAYER:      modules / outlets (API contract)
DEPENDS ON: pydantic, modules.outlets.geo
USED BY:    modules.outlets.router_admin, router_customer
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.common.static_data.catalog import OutletStatus
from app.common.static_data.gst_states import gstin_matches_state, is_valid_state_code
from app.modules.outlets.geo import GeoJsonPolygon

Lat = Annotated[float, Field(ge=-90, le=90, examples=[12.9716])]
Lng = Annotated[float, Field(ge=-180, le=180, examples=[77.5946])]
_TIMEZONES = frozenset(available_timezones())


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OutletCreateRequest(_Request):
    """New outlet (created as DRAFT; activate with PATCH status=ACTIVE)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "code": "BLR-IND",
                    "name": "Indiranagar Kitchen",
                    "address_line": "12, 100 Feet Road",
                    "city": "Bengaluru",
                    "state_code": "29",
                    "pincode": "560038",
                    "lat": 12.9719,
                    "lng": 77.6412,
                    "timezone": "Asia/Kolkata",
                    "fssai_number": "11223344556677",
                    "gstin": "29ABCDE1234F1Z5",
                }
            ]
        },
    )

    code: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z0-9-]{2,16}$")]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
    address_line: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=300)]
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=80)]
    state_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{2}$")] = Field(description="GST state code")
    pincode: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{5}$")]
    lat: Lat
    lng: Lng
    timezone: str = Field(default="Asia/Kolkata", description="IANA timezone")
    fssai_number: Annotated[str, StringConstraints(pattern=r"^[0-9]{14}$")]
    gstin: Annotated[str, StringConstraints(to_upper=True, pattern=r"^[0-9]{2}[A-Z0-9]{13}$")]
    auto_accept: bool = False
    invoice_series: (
        Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z][A-Za-z0-9]{0,3}$")]
        | None
    ) = Field(
        default=None,
        examples=["BLR1"],
        description="7c-2: invoice number prefix (1-4, starting with a letter; unique). Omitted: 4 digits are assigned",
    )

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        if value not in _TIMEZONES:
            raise ValueError("unknown IANA timezone")
        return value

    @model_validator(mode="after")
    def _gst_state(self) -> OutletCreateRequest:
        # RULE (5a-1): a current GST state code, and the GSTIN must belong to it (first two digits)
        if not is_valid_state_code(self.state_code):
            raise ValueError("state_code is not a current GST state / UT code")
        if not gstin_matches_state(self.gstin, self.state_code):
            raise ValueError("gstin must start with the outlet's state_code")
        return self


class OutletUpdateRequest(_Request):
    """Partial update; only sent fields change."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)] | None = None
    address_line: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=300)] | None = None
    lat: Lat | None = None
    lng: Lng | None = None
    timezone: str | None = None
    fssai_number: Annotated[str, StringConstraints(pattern=r"^[0-9]{14}$")] | None = None
    gstin: Annotated[str, StringConstraints(to_upper=True, pattern=r"^[0-9]{2}[A-Z0-9]{13}$")] | None = None
    auto_accept: bool | None = None
    status: OutletStatus | None = None
    invoice_series: (
        Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z][A-Za-z0-9]{0,3}$")]
        | None
    ) = Field(default=None, description="Only until the outlet's first invoice (409 INVOICE_SERIES_LOCKED after)")

    @model_validator(mode="after")
    def _both_coords(self) -> OutletUpdateRequest:
        if (self.lat is None) != (self.lng is None):
            raise ValueError("send lat and lng together")
        if self.timezone is not None and self.timezone not in _TIMEZONES:
            raise ValueError("unknown IANA timezone")
        return self


class OutletOut(BaseModel):
    """An outlet (admin view)."""

    id: uuid.UUID
    code: str
    name: str
    address_line: str
    city: str
    state_code: str
    pincode: str
    lat: float
    lng: float
    timezone: str
    fssai_number: str
    gstin: str
    invoice_series: str = Field(examples=["BLR1"], description="Invoice numbers: SERIES/2627/000123")
    is_open: bool
    auto_accept: bool
    status: str
    created_at: datetime


class WindowIn(BaseModel):
    """One opening window. `closes_at <= opens_at` = past midnight."""

    model_config = ConfigDict(extra="forbid")

    weekday: int = Field(ge=0, le=6, description="0 = Monday", examples=[0])
    opens_at: time = Field(examples=["11:00"])
    closes_at: time = Field(examples=["23:00"])

    @model_validator(mode="after")
    def _non_empty(self) -> WindowIn:
        if self.opens_at == self.closes_at:
            raise ValueError("opens_at and closes_at must differ")
        return self


class TimingsRequest(_Request):
    """The complete weekly schedule (replaces the existing one)."""

    windows: list[WindowIn] = Field(max_length=50)


class HolidayRequest(_Request):
    """A closed day (outlet-local date)."""

    day: date
    reason: str | None = Field(default=None, max_length=200, examples=["Diwali"])


class HolidayOut(BaseModel):
    """A closed day."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    day: date
    reason: str | None


class ZoneRequest(_Request):
    """A delivery zone polygon with its terms."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    area: GeoJsonPolygon
    fee_paise: int = Field(ge=0, le=100_000, examples=[3000])
    min_order_paise: int = Field(default=0, ge=0, le=1_000_000, examples=[19900])
    eta_minutes: int = Field(ge=1, le=300, examples=[35])
    is_active: bool = True


class ZoneOut(BaseModel):
    """A delivery zone with its polygon as GeoJSON."""

    id: uuid.UUID
    name: str
    area: dict[str, Any]
    fee_paise: int
    min_order_paise: int
    eta_minutes: int
    is_active: bool


# ---------------------------------------------------------------- customer
class NearbyOutletOut(BaseModel):
    """An outlet near the customer."""

    id: uuid.UUID
    code: str
    name: str
    address_line: str
    lat: float
    lng: float
    distance_m: int = Field(examples=[1840])
    is_open_now: bool


class ServiceabilityOut(BaseModel):
    """Whether (and from where) the point can be delivered to."""

    serviceable: bool
    options: list[dict[str, Any]] = Field(
        description="One entry per covering zone: outlet, fee, minimum order, ETA, open now",
        examples=[
            [
                {
                    "outlet_id": "01a0...",
                    "outlet_name": "Indiranagar Kitchen",
                    "zone": "Core",
                    "fee_paise": 3000,
                    "min_order_paise": 19900,
                    "eta_minutes": 35,
                    "is_open_now": True,
                }
            ]
        ],
    )


SortOrder = Literal["asc", "desc"]
