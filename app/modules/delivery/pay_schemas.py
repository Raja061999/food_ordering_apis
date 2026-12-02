"""
PURPOSE:    Rider pay API schemas (9c-2a, ADR 0044): rate cards, earnings (the rider's own and a manager's view), the
            variance review queue and decision, maker-checker adjustments; 9c-2b-1 (ADR 0045): payout accounts,
            payout batches and their lines, a rider's own payouts.
LAYER:      modules / delivery (HTTP schemas)
DEPENDS ON: pydantic, delivery.models, static_data.rider_pay
USED BY:    delivery.router_pay, delivery.router_payouts, delivery.router_rider (GET /rider/earnings, /rider/payouts)

No customer data anywhere here: deliveries are ids; a breakdown is amounts and metres. A payout account is the IFSC,
the holder's name and the LAST 4 digits: the full account number is accepted once (AccountIn) and never returned.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.common.static_data.rider_cash import NOTE_MAX
from app.common.static_data.rider_pay import (
    ACCOUNT_NUMBER_PATTERN,
    HOLDER_NAME_MAX,
    IFSC_PATTERN,
    RATE_BASE_MAX_PAISE,
    RATE_INCLUDED_MAX_M,
    RATE_PER_KM_MAX_PAISE,
    REASON_MAX,
    ROAD_FACTOR_BP_RANGE,
    AdjustmentTarget,
    Resolution,
)
from app.modules.delivery.models import RiderEarningEntry, RiderRateCard


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- rate cards
class RateCardIn(_In):
    base_paise: int = Field(ge=0, le=RATE_BASE_MAX_PAISE, examples=[3000], description="Per delivered order")
    per_km_paise: int = Field(
        ge=0, le=RATE_PER_KM_MAX_PAISE, examples=[800], description="Per road km beyond `included_m`"
    )
    included_m: int = Field(ge=0, le=RATE_INCLUDED_MAX_M, examples=[2000], description="Road metres the base covers")
    failed_attempt_paise: int = Field(
        ge=0, le=RATE_BASE_MAX_PAISE, examples=[1500], description="A failed delivery (rode out and back)"
    )
    road_factor_bp: int | None = Field(
        default=None,
        ge=ROAD_FACTOR_BP_RANGE[0],
        le=ROAD_FACTOR_BP_RANGE[1],
        examples=[13500],
        description="Road / straight-line distance in basis points (13500 = 1.35x); default: the ETA's factor",
    )
    effective_from: datetime | None = Field(
        default=None,
        description="Now (default) or later. The past only BEFORE the outlet's earliest card (it then prices the "
        "deliveries waiting for a first card); otherwise 422",
    )


class RateCardOut(BaseModel):
    id: uuid.UUID
    outlet_id: uuid.UUID
    effective_from: datetime
    base_paise: int
    per_km_paise: int
    included_m: int
    failed_attempt_paise: int
    road_factor_bp: int
    created_by: uuid.UUID
    created_at: datetime
    current: bool = Field(default=False, description="The card in force now")
    priced_pending: int = Field(default=0, description="Publish: waiting deliveries this card priced at once")

    @classmethod
    def of(cls, c: RiderRateCard, *, current: bool = False, priced_pending: int = 0) -> RateCardOut:
        out = cls.model_validate(c, from_attributes=True)
        out.current, out.priced_pending = current, priced_pending
        return out


# ---------------------------------------------------------------- earnings
class EarningEntryOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(examples=["EARNING"])
    amount_paise: int = Field(description="Effect on the earnings balance (+ earned, - deducted)")
    delivery_id: uuid.UUID | None
    rate_card_id: uuid.UUID | None
    straight_m: int | None = Field(description="EARNING: outlet -> drop-off, straight line (measured at the finish)")
    breakdown: dict[str, Any] | None = Field(
        description="EARNING: every input and part of the pay (recomputable); ADJUSTMENT: the reason"
    )
    cash_entry_id: uuid.UUID | None = Field(description="DEDUCTION: the cash RESOLUTION it pays")
    adjustment_id: uuid.UUID | None
    payout_line_id: uuid.UUID | None = Field(description="PAYOUT / PAYOUT_REVERSAL: the payout line")
    pay_period: int = Field(description="The pay period the row belongs to (1, 2, ...: a payout draft closes one)")
    actor_id: uuid.UUID | None = Field(
        description="NULL: priced by the rider-earnings consumer (EARNING) or given back by the expiry job"
    )
    created_at: datetime

    @classmethod
    def of(cls, e: RiderEarningEntry) -> EarningEntryOut:
        return cls.model_validate(e, from_attributes=True)


class PeriodOut(BaseModel):
    number: int = Field(description="This pay period's number (a payout draft closes it and starts the next)")
    earned_paise: int = Field(description="EARNING total since the last payout")
    deducted_paise: int = Field(description="DEDUCTION total since the last payout")
    deductible_paise: int = Field(description="How much a reviewer's DEDUCT could take now (the cap)")


class SpanOut(BaseModel):
    earned_paise: int
    deliveries: int


class EarningsOut(BaseModel):
    rider_id: uuid.UUID
    earnings_balance_paise: int = Field(description="Earned, not paid out yet")
    period: PeriodOut
    shortfall_open_paise: int = Field(description="Cash shortfalls still open (a reviewer decides each)")
    today: SpanOut = Field(description="The home outlet's local day (DB clock)")
    week: SpanOut = Field(description="The home outlet's local week, from Monday")
    entries: list[EarningEntryOut] = Field(description="The newest entries (at most 200)")


# ---------------------------------------------------------------- variance review
class ReviewItemOut(BaseModel):
    variance_id: uuid.UUID
    rider_id: uuid.UUID
    rider_name: str
    direction: str = Field(examples=["SHORT"], description="SHORT (DEDUCT / WAIVE) or OVER (CONFIRM)")
    variance_paise: int = Field(description="counted - balance at the settle")
    open_paise: int = Field(description="SHORT: still to be decided; OVER: 0")
    reason_code: str | None
    needs_review: bool = Field(description="Flagged at the deposit (an overage or above the review threshold)")
    counted_by: uuid.UUID = Field(description="The cashier (who may not decide it)")
    pos_shift_id: uuid.UUID | None
    decisions: int
    created_at: datetime


class ResolveIn(_In):
    decision: Resolution
    amount_paise: int | None = Field(
        default=None,
        ge=1,
        description="DEDUCT / WAIVE: 1..open_paise (a DEDUCT takes at most the cap; the rest stays open)",
    )
    expected_open_paise: int | None = Field(
        default=None, ge=0, description="DEDUCT / WAIVE: the open_paise you were shown (409 if it changed)"
    )
    note: str = Field(min_length=3, max_length=NOTE_MAX, description="Why (no customer details)")


class ResolveOut(BaseModel):
    variance_id: uuid.UUID
    resolution_id: uuid.UUID
    decision: str
    requested_paise: int = Field(description="What the reviewer asked for (0: CONFIRM)")
    amount_paise: int = Field(description="What was actually decided (a DEDUCT: at most the cap)")
    capped: bool = Field(description="True: the cap took less than requested; the rest stays open on the variance")
    open_paise: int = Field(description="Still open on this variance (carried forward to a later decision)")
    shortfall_open_paise: int = Field(description="The rider's open shortfall now")
    earnings_balance_paise: int


# ---------------------------------------------------------------- adjustments
class AdjustmentIn(_In):
    target: AdjustmentTarget
    amount_paise: int = Field(examples=[-2500], description="Signed: the effect on the target balance; never 0")
    reason: str = Field(min_length=5, max_length=REASON_MAX, description="Why (no customer details)")
    related_entry_id: uuid.UUID | None = Field(
        default=None, description="The cash entry being corrected (CASH: its POS shift must be closed)"
    )


class DecideIn(_In):
    version: int = Field(ge=1, description="The adjustment's version you were shown (409 if it changed)")


class AdjustmentOut(BaseModel):
    id: uuid.UUID
    rider_id: uuid.UUID
    outlet_id: uuid.UUID
    target: str
    amount_paise: int
    reason: str
    related_entry_id: uuid.UUID | None
    status: str
    requested_by: uuid.UUID
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    expires_at: datetime = Field(description="Undecided by then -> EXPIRED")
    version: int
    created_at: datetime


# ---------------------------------------------------------------- 9c-2b-1: payouts (ADR 0045)
class AccountIn(_In):
    holder_name: str = Field(
        min_length=2, max_length=HOLDER_NAME_MAX, description="As the bank has it (personal data: never logged)"
    )
    ifsc: str = Field(pattern=IFSC_PATTERN, examples=["HDFC0001234"], description="The branch's IFSC (upper case)")
    account_number: str = Field(
        pattern=ACCOUNT_NUMBER_PATTERN,
        examples=["000123456789"],
        description="9-18 digits. Only the LAST 4 are kept; the number itself is never stored, logged or returned",
    )

    @field_validator("ifsc", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("holder_name", mode="before")
    @classmethod
    def _strip(cls, v: object) -> object:
        return " ".join(v.split()) if isinstance(v, str) else v


class AccountOut(BaseModel):
    rider_id: uuid.UUID
    holder_name: str
    ifsc: str
    last4: str = Field(description="The account number's last 4 digits (all that is stored)")
    changed_by: uuid.UUID
    changed_at: datetime = Field(description="Set or last changed (DB clock): the payout hold starts here")
    payable_from: datetime = Field(description="changed_at + RIDER_PAYOUT_ACCOUNT_HOLD_HOURS: drafts skip it before")
    registered: bool = Field(
        description="The bank registered it (9c-2b-2). False: entered before the bank step, enter it again"
    )
    failed_at: datetime | None = Field(
        default=None, description="The bank refused a transfer to it: drafts skip it until it is entered again"
    )
    failure_code: str | None = Field(default=None, examples=["ACCOUNT_CLOSED"], description="The bank's reason")
    version: int


class PayoutLineOut(BaseModel):
    id: uuid.UUID
    rider_id: uuid.UUID
    rider_name: str | None = None
    amount_paise: int = Field(description="The rider's whole balance at the draft")
    status: str = Field(
        examples=["HELD"],
        description="HELD (draft) / APPROVED (to be sent) / SENDING (sent, waiting for the bank) / PAID / FAILED (the "
        "bank refused it: the money went back to the balance) / REVERSED (cancelled or expired: money given back)",
    )
    ifsc: str
    last4: str
    holder_name: str | None = None
    account_changed_at: datetime | None = Field(
        default=None, description="When the account last changed before the draft (check recent changes)"
    )
    attempts: int = Field(default=0, description="Calls to the bank for this line (the same transfer key each time)")
    sent_at: datetime | None = Field(default=None, description="The latest send")
    bank_ref: str | None = Field(default=None, description="The bank's transfer reference (for the bank statement)")
    failure_code: str | None = Field(default=None, examples=["ACCOUNT_CLOSED"], description="FAILED: the bank's code")
    settled_at: datetime | None = Field(default=None, description="When the bank's final answer arrived")


class PayoutSkipOut(BaseModel):
    rider_id: uuid.UUID
    balance_paise: int
    reason: str = Field(
        examples=["ACCOUNT_ON_HOLD"],
        description="NO_ACCOUNT / ACCOUNT_ON_HOLD / ACCOUNT_NOT_REGISTERED (enter it again) / ACCOUNT_FAILED (the "
        "bank refused a transfer to it: enter it again)",
    )


class PayoutBatchOut(BaseModel):
    id: uuid.UUID
    outlet_id: uuid.UUID
    status: str = Field(
        examples=["DRAFT"],
        description="DRAFT / APPROVED (being sent) / COMPLETED (the bank answered for every line) / CANCELLED / "
        "EXPIRED",
    )
    total_paise: int
    line_count: int
    created_by: uuid.UUID
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    expires_at: datetime = Field(description="A DRAFT not approved by then EXPIRES (the money goes back)")
    note: str | None = Field(description="Why it was cancelled")
    version: int
    created_at: datetime
    paid_count: int = Field(default=0, description="Lines the bank paid")
    paid_paise: int = 0
    failed_count: int = Field(default=0, description="Lines the bank refused (their money went back)")
    failed_paise: int = 0
    completed_at: datetime | None = None


class PayoutDraftOut(PayoutBatchOut):
    lines: list[PayoutLineOut]
    skipped: list[PayoutSkipOut] = Field(description="Riders with enough balance this draft could not pay, and why")


class PayoutBatchDetailOut(PayoutBatchOut):
    lines: list[PayoutLineOut]


class PayoutDecideIn(_In):
    version: int = Field(ge=1, description="The batch's version you were shown (409 if it changed)")


class PayoutCancelIn(PayoutDecideIn):
    note: str = Field(min_length=5, max_length=REASON_MAX, description="Why (no customer details)")


class MyAccountOut(BaseModel):
    ifsc: str
    last4: str
    changed_at: datetime
    payable_from: datetime
    registered: bool = Field(description="False: ask your manager to enter it again")
    failed: bool = Field(description="The bank refused a payment to it: ask your manager to enter it again")


class MyPayoutOut(BaseModel):
    id: uuid.UUID
    batch_id: uuid.UUID
    batch_status: str
    amount_paise: int
    status: str
    ifsc: str
    last4: str
    created_at: datetime
    decided_at: datetime | None = Field(description="When the batch was approved / cancelled / expired")
    settled_at: datetime | None = Field(default=None, description="When the bank paid (PAID) or refused (FAILED) it")
    failure_code: str | None = Field(default=None, description="FAILED: the bank's reason (the money is back)")


class MyPayoutsOut(BaseModel):
    earnings_balance_paise: int = Field(description="Earned, not in a payout yet")
    account: MyAccountOut | None = Field(description="Where your payouts go (tell your manager if it is not yours)")
    payouts: list[MyPayoutOut] = Field(description="Newest first")
