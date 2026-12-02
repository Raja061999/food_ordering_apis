"""
PURPOSE:    Delivery API schemas (9a): rider profiles / KYC, shifts, positions, offers, deliveries (dispatcher view and
            the rider's own view with the drop-off), the actions' bodies, commands; 9c-1: COD cash (deposit,
            reversal, a rider's entries / shifts, the outlet's riders holding cash, my cash). 9c-2a pay schemas:
            delivery.pay_schemas.
LAYER:      modules / delivery (HTTP schemas)
DEPENDS ON: pydantic, delivery.models, static_data.delivery
USED BY:    delivery.router_admin, delivery.router_rider

PII: the drop-off (customer name, address, location) appears ONLY in the rider's view of a delivery they hold
(ACCEPTED / PICKED_UP); dispatchers see the order id and status. A rider's position is never in these responses.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.common.static_data.delivery import ConfirmReason, FailReason, KycStatus, Vehicle
from app.common.static_data.rider_cash import NOTE_MAX, DepositMode, VarianceReason
from app.modules.delivery.models import Delivery, DeliveryOffer, Rider, RiderCashEntry, RiderShift
from app.modules.delivery.photos import PhotoView
from app.modules.kitchen.models import CommandLog


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RiderIn(_In):
    admin_user_id: uuid.UUID = Field(description="A staff account holding the RIDER role")
    home_outlet_id: uuid.UUID
    vehicle: Vehicle = Vehicle.MOTORBIKE
    max_active: int = Field(default=2, ge=1, le=5, description="Deliveries carried at once")


class KycIn(_In):
    status: KycStatus = Field(description="VERIFIED lets the rider go on duty; anything else takes them off duty")


class RiderOut(BaseModel):
    id: uuid.UUID
    admin_user_id: uuid.UUID
    home_outlet_id: uuid.UUID
    vehicle: str
    kyc_status: str
    max_active: int
    active_count: int
    on_duty: bool
    is_active: bool
    version: int
    cash_in_hand_paise: int = Field(default=0, description="9c-1: COD cash the rider holds now")
    shortfall_open_paise: int = Field(default=0, description="9c-1: short deposits not resolved yet")
    earnings_balance_paise: int = Field(default=0, description="9c-2a: earned, not paid out yet")

    @classmethod
    def of(cls, r: Rider) -> RiderOut:
        return cls.model_validate(r, from_attributes=True)


class ShiftOut(BaseModel):
    id: uuid.UUID
    rider_id: uuid.UUID
    started_at: datetime
    ended_at: datetime | None
    # 9c-1: set when a shift ENDS while the rider still holds cash (allowed; hand it in at the outlet)
    cash_in_hand_paise: int | None = None
    shortfall_open_paise: int | None = None
    warning: str | None = Field(default=None, examples=["You still hold 1,250.00 in cash: hand it in at the outlet."])

    @classmethod
    def of(cls, s: RiderShift) -> ShiftOut:
        return cls.model_validate(s, from_attributes=True)

    @classmethod
    def ended(cls, s: RiderShift, cash: int, shortfall: int) -> ShiftOut:
        out = cls.of(s)
        out.cash_in_hand_paise, out.shortfall_open_paise = cash, shortfall
        if cash:
            out.warning = f"You still hold {cash / 100:,.2f} in cash: hand it in at the outlet."
        return out


class PositionIn(_In):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    recorded_at: datetime = Field(description="The device's time of the fix (a newer fix always wins)")


class FixIn(_In):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    recorded_at: datetime = Field(description="The device's time of this fix (UTC offset required)")
    accuracy_m: int | None = Field(default=None, ge=0, le=10_000)
    speed_kmh: int | None = Field(default=None, ge=0, le=300)


class FixesIn(_In):
    fixes: list[FixIn] = Field(min_length=1, max_length=500, description="Oldest first or not: order does not matter")


class FixesOut(BaseModel):
    stored: int = Field(description="New fixes added to the history")
    duplicates: int = Field(description="Already stored (same device time): a retried batch")
    too_old: int = Field(description="Older than RIDER_LOCATION_MAX_AGE_H: skipped")
    latest_applied: bool = Field(description="The newest fix became your current position")
    latest_recorded_at: datetime


class TrackPointOut(BaseModel):
    recorded_at: datetime
    lat: float
    lng: float
    speed_kmh: int | None


class TrackOut(BaseModel):
    delivery_id: uuid.UUID
    rider_id: uuid.UUID | None
    points: list[TrackPointOut]
    truncated: bool = Field(description="More points exist than RIDER_TRACK_MAX_POINTS")


class PositionOut(BaseModel):
    applied: bool = Field(description="false: an older fix than the stored one (out of order): ignored")
    recorded_at: datetime


class OfferOut(BaseModel):
    id: uuid.UUID
    delivery_id: uuid.UUID
    offered_at: datetime
    expires_at: datetime
    outcome: str

    @classmethod
    def of(cls, o: DeliveryOffer) -> OfferOut:
        return cls.model_validate(o, from_attributes=True)


class DeliveryOut(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    outlet_id: uuid.UUID
    attempt: int
    status: str
    rider_id: uuid.UUID | None
    assigned_at: datetime | None
    picked_up_at: datetime | None
    finished_at: datetime | None
    fail_reason: str | None
    cod_due_paise: int = Field(description="Cash to collect at the door (COD); 0 otherwise")
    has_photo: bool = Field(
        default=False, description="9c-3: a handover photo was started for it (see its /photo for the state)"
    )
    version: int

    @classmethod
    def of(cls, d: Delivery) -> DeliveryOut:
        out = cls.model_validate(d, from_attributes=True)
        out.has_photo = d.photo_upload_id is not None
        return out


class DropOff(BaseModel):
    """Where the rider takes the food (only for the rider holding the delivery)."""

    customer_name: str
    address: dict[str, Any] | None
    lat: float | None
    lng: float | None


class RiderDeliveryOut(DeliveryOut):
    drop_off: DropOff | None = Field(default=None, description="Only while the delivery is yours and active")


class DeliverIn(_In):
    code: str = Field(pattern=r"^[0-9]{4}$", description="The 4-digit code the customer sees")


class FailIn(_In):
    reason: FailReason
    note: str | None = Field(default=None, max_length=300, description="No customer details here")


class AssignRiderIn(_In):
    rider_id: uuid.UUID
    cash_limit_override_reason: str | None = Field(
        default=None,
        min_length=5,
        max_length=300,
        description="9c-1: give a COD delivery to a rider past the cash limit (needs dispatch:override_cash_limit)",
    )


class ConfirmIn(_In):
    reason: ConfirmReason = Field(description="9c-1: why the code could not prove it (stored with the COD cash)")
    note: str = Field(min_length=3, max_length=300, description="Why the code could not prove the handover")


# ================================================================ 9c-1: COD cash (ADR 0043)
class CashDepositIn(_In):
    counted_paise: int = Field(ge=0, le=10_000_000, examples=[125000], description="Cash the cashier counted")
    expected_balance_paise: int = Field(
        ge=0, examples=[125000], description="The rider's cash_in_hand_paise you were shown (409 if it changed)"
    )
    mode: DepositMode = Field(description="SETTLE: everything (variance recorded); PARTIAL: 0 < counted < balance")
    reason_code: VarianceReason | None = Field(default=None, description="Required when a SETTLE count differs")
    note: str | None = Field(default=None, max_length=NOTE_MAX, description="No customer details here")


class CashDepositOut(BaseModel):
    rider_id: uuid.UUID
    mode: str
    counted_paise: int
    variance_paise: int = Field(description="counted - balance (SETTLE only): - short (tracked), + over (flagged)")
    needs_review: bool
    cash_in_hand_paise: int
    shortfall_open_paise: int
    deposit_id: uuid.UUID | None
    variance_id: uuid.UUID | None
    pos_shift_id: uuid.UUID


class CashReverseIn(_In):
    reason: str = Field(min_length=5, max_length=NOTE_MAX, description="Why the deposit is reversed (no PII)")


class CashEntryOut(BaseModel):
    id: uuid.UUID
    rider_id: uuid.UUID
    kind: str = Field(examples=["COLLECTION"])
    amount_paise: int = Field(description="Effect on the rider's cash in hand (+ collected, - deposited)")
    shortfall_paise: int
    delivery_id: uuid.UUID | None
    order_id: uuid.UUID | None
    proof: str | None = Field(description="COLLECTION: CODE / DISPATCHER")
    settlement_state: str | None = Field(description="COLLECTION: HELD (with the rider) / DEPOSITED (in a drawer)")
    settled_by_id: uuid.UUID | None
    pos_shift_id: uuid.UUID | None
    related_id: uuid.UUID | None
    reverses_id: uuid.UUID | None
    reason_code: str | None
    needs_review: bool
    resolution: str | None = Field(default=None, description="9c-2a RESOLUTION: DEDUCT / WAIVE / CONFIRM")
    adjustment_id: uuid.UUID | None = Field(default=None, description="9c-2a ADJUSTMENT: the approved request")
    actor_id: uuid.UUID
    created_at: datetime

    @classmethod
    def of(cls, e: RiderCashEntry) -> CashEntryOut:
        return cls.model_validate(e, from_attributes=True)


class CashTodayOut(BaseModel):
    collected_paise: int
    collections: int
    deposited_paise: int
    variance_paise: int
    reversed_paise: int


class MyCashOut(BaseModel):
    cash_in_hand_paise: int
    shortfall_open_paise: int
    cash_held_since: datetime | None
    today: CashTodayOut = Field(description="Your home outlet's local day (DB clock)")
    entries: list[CashEntryOut] = Field(description="Your newest cash entries (at most 200)")


class HoldingRiderOut(BaseModel):
    rider_id: uuid.UUID
    admin_user_id: uuid.UUID
    name: str
    cash_in_hand_paise: int
    shortfall_open_paise: int
    cash_held_since: datetime | None
    on_duty: bool


class OutletCashTotalsOut(BaseModel):
    riders_holding: int
    cash_in_hand_paise: int
    riders_short: int
    shortfall_open_paise: int
    held_too_long: int = Field(description="Riders holding cash longer than RIDER_CASH_MAX_HOLD_HOURS")


class OutletCashOut(BaseModel):
    riders: list[HoldingRiderOut] = Field(description="Most cash first")
    totals: OutletCashTotalsOut = Field(description="Over ALL the outlet's riders (not just this page)")
    next_cursor: str | None = Field(description="Pass as `after` for the next page; null = last page")


class ShiftCashOut(BaseModel):
    shift_id: uuid.UUID
    started_at: datetime
    ended_at: datetime | None
    collected_paise: int
    collections: int
    deposited_paise: int
    variance_paise: int
    reversed_paise: int


class DeliveryCommandOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(examples=["ASSIGN_RIDER"])
    target_id: uuid.UUID
    actor_id: uuid.UUID
    params: dict[str, Any] = Field(description="before_rider_id / after_rider_id: what an undo restores")
    undoes_id: uuid.UUID | None
    created_at: datetime

    @classmethod
    def of(cls, row: CommandLog) -> DeliveryCommandOut:
        return cls.model_validate(row, from_attributes=True)


# ---------------------------------------------------------------- 9c-3: photo proof of delivery
class PhotoStartIn(BaseModel):
    """The photo you are about to upload (one part: delivery photos are at most 10 MB)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"filename": "door.jpg", "content_type": "image/jpeg", "size": 812345}]},
    )

    filename: str = Field(min_length=1, max_length=255, description="Shown only to staff; never part of the key")
    content_type: str = Field(max_length=100, description="image/jpeg, image/png or image/webp")
    size: int = Field(gt=0, le=10 * 1024 * 1024, description="Exact size in bytes")
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", description="Optional; verified when processed")


class DeliveryPhotoOut(BaseModel):
    delivery_id: uuid.UUID
    attempt: int
    state: str = Field(
        examples=["READY"],
        description="UPLOADED / PROCESSING: being checked; READY: viewable (url); REJECTED / FAILED: unusable (the "
        "rider may replace it within the window); PURGED: deleted by the retention rule",
    )
    url: str | None = Field(
        description="READY only: a short-lived link to the re-encoded copy (no camera metadata). Do not store it"
    )
    expires_at: datetime | None

    @classmethod
    def of(cls, v: PhotoView) -> DeliveryPhotoOut:
        return cls(delivery_id=v.delivery_id, attempt=v.attempt, state=v.state, url=v.url, expires_at=v.expires_at)
