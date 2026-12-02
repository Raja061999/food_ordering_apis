"""
PURPOSE:    Rider pay enums and limits (Phase 9c-2a, ADR 0044): earnings ledger kinds, rate-card bounds, how a deposit
            variance is resolved (DEDUCT / WAIVE / CONFIRM), maker-checker adjustments and the events; 9c-2b-1
            (ADR 0045): payout batches, their lines and the payout account rules.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.delivery (earnings, settlement, payouts, models CHECKs, routers), migrations 0046 / 0047,
            scripts/verify_rider_earnings.py, tests

RULES (the earnings ledger, `rider_earnings_ledger`):
  - every row is an EFFECT on the rider's stored earnings balance (`riders.earnings_balance_paise`, CHECK >= 0):
    + an EARNING (one per delivery, priced by the rate card in force when it finished), - a DEDUCTION (part of a
    cash shortfall, decided by a reviewer), +/- an ADJUSTMENT (requested by one person, approved by another);
  - append-only (trigger): no UPDATE, no DELETE, no TRUNCATE by the app role;
  - an EARNING keeps its rate card, the delivery's stored straight-line distance and every input in its breakdown, so
    it can be recomputed exactly (integer paise, integer metres, the road factor in basis points: no floats anywhere
    in the arithmetic). The card is the one in force at the delivery's finished_at, never the consumer's clock;
  - a delivery with NO card in force is not written to the ledger: it waits in rider_earnings_pending (mutable) and
    is priced when a card covering it is published (the publish path, then the pending sweep job);
  - a FAILED delivery pays the failed-attempt pay only with PROOF of an attempt at the door (ATTEMPT_REASONS + a
    fresh rider fix within DELIVERY_ATTEMPT_RADIUS_M of the drop-off, both captured at the fail); otherwise 0;
  - the PAY PERIOD (since the last payout) counts EARNING rows (`earned_period_paise`) and DEDUCTION rows
    (`deducted_period_paise`): the deduction cap is RIDER_DEDUCTION_MAX_PCT of the first, minus the second, and never
    more than the balance. 9c-2b-1: the period is a NUMBER (`riders.pay_period`, from 1), stamped on every ledger row
    by a database trigger from the rider row; a payout draft closes it (its PAYOUT row carries the closing number),
    then the rider starts the next one with both totals at 0. A timestamp cannot mark the boundary: created_at is the
    transaction's START, not the order the rows were written in under the rider lock.

RULES (payouts, 9c-2b-1, ADR 0045):
  - a DRAFT batch takes each listed rider's WHOLE balance at once (a PAYOUT row, negative): money on its way out can
    no longer be deducted or adjusted away. CANCEL / EXPIRY gives it back (a PAYOUT_REVERSAL row, positive) in the
    period current at that moment (the closed period's cap is not restored: that only ever favours the rider);
  - a rider is listed only with at least RIDER_PAYOUT_MIN_PAISE, a payout account, and that account unchanged for
    RIDER_PAYOUT_ACCOUNT_HOLD_HOURS (account takeover is the classic payout fraud); the others are returned as
    `skipped` with the reason;
  - approve: a DIFFERENT person (CHECK four_eyes), never a rider of the batch; above RIDER_PAYOUT_LARGE_BATCH_PAISE
    also rider_pay:payout_approve_large (head office). One DRAFT per outlet at a time (partial unique index);
  - 9c-2b-2 (ADR 0046): an APPROVED batch's lines go to the bank (the PayoutBank port; a simulated bank in the
    local family, none in the cloud family: payments are simulated only). A line is APPROVED -> SENDING (claimed) ->
    PAID (the bank moved the money) or FAILED (the bank refused: one PAYOUT_REVERSAL gives the money back and the
    account is flagged, so the next draft skips it until a manager enters it again). Once SENDING, only the BANK'S
    ANSWER moves a line (a timeout is an unknown outcome: asked again later, the transfer key is the line id, never
    a new one). A batch is COMPLETED when every line is PAID or FAILED.
"""

from __future__ import annotations

from enum import StrEnum


class EarningKind(StrEnum):
    EARNING = "EARNING"  # one delivery's pay (DELIVERED: base + distance; FAILED: the failed-attempt pay)
    DEDUCTION = "DEDUCTION"  # a shortfall taken out of earnings (a reviewer's DEDUCT; never automatic)
    ADJUSTMENT = "ADJUSTMENT"  # a correction / bonus, approved by a second person
    PAYOUT = "PAYOUT"  # 9c-2b-1: the balance taken by a payout draft (negative; one per payout line)
    PAYOUT_REVERSAL = "PAYOUT_REVERSAL"  # 9c-2b-1: a cancelled / expired line's money given back (positive; once)


class EarningOutcome(StrEnum):
    """What the delivery's rider was paid for (the delivery's terminal status)."""

    DELIVERED = "DELIVERED"
    FAILED = "FAILED"


class Resolution(StrEnum):
    """A reviewer's decision on a deposit variance (four eyes: never the cashier who counted it, never the rider)."""

    DEDUCT = "DEDUCT"  # SHORT: the rider pays it from earnings (capped); the open shortfall goes down
    WAIVE = "WAIVE"  # SHORT: the outlet absorbs it; the open shortfall goes down
    CONFIRM = "CONFIRM"  # OVER: the extra cash stays in the drawer as recorded; the review is closed


SHORT_DECISIONS: frozenset[Resolution] = frozenset({Resolution.DEDUCT, Resolution.WAIVE})


class AdjustmentTarget(StrEnum):
    """Which balance a maker-checker adjustment changes."""

    CASH = "CASH"  # cash in hand: a correction after the deposit's POS shift closed (the drawer is not touched)
    EARNINGS = "EARNINGS"  # the earnings balance: a mispriced delivery, a bonus, a goodwill payment


class AdjustmentStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"  # nobody decided it before expires_at (the delivery.adjustments_expire job; never decided)


DECIDED: frozenset[AdjustmentStatus] = frozenset({AdjustmentStatus.APPROVED, AdjustmentStatus.REJECTED})


class PayoutBatchStatus(StrEnum):
    """A payout batch (9c-2b-1; 9c-2b-2: COMPLETED once the bank answered for every line)."""

    DRAFT = "DRAFT"  # the money is taken from the balances; waiting for a second person
    APPROVED = "APPROVED"  # a second person approved it (four eyes in the DB); its lines are being sent
    COMPLETED = "COMPLETED"  # 9c-2b-2: every line is PAID or FAILED (paid_count / failed_count say how many)
    CANCELLED = "CANCELLED"  # cancelled while a draft: every line's money given back
    EXPIRED = "EXPIRED"  # nobody approved it before expires_at (the delivery.payouts_expire job): money given back


class PayoutLineStatus(StrEnum):
    """One rider's line in a batch (9c-2b-1; 9c-2b-2: SENDING / PAID / FAILED)."""

    HELD = "HELD"  # in a DRAFT batch: the rider's money is held for it
    APPROVED = "APPROVED"  # the batch was approved: waiting to be sent
    SENDING = "SENDING"  # 9c-2b-2: claimed by a sender; only the bank's answer moves it on
    PAID = "PAID"  # 9c-2b-2: the bank moved the money (bank_ref)
    FAILED = "FAILED"  # 9c-2b-2: the bank refused it: a PAYOUT_REVERSAL gave the money back
    REVERSED = "REVERSED"  # the batch was cancelled / expired: a PAYOUT_REVERSAL gave the money back


class PayoutSkipReason(StrEnum):
    """Why a rider with enough balance is not in a draft (returned with the draft; nothing stored)."""

    NO_ACCOUNT = "NO_ACCOUNT"
    ACCOUNT_ON_HOLD = "ACCOUNT_ON_HOLD"  # changed less than RIDER_PAYOUT_ACCOUNT_HOLD_HOURS ago
    # 9c-2b-2
    ACCOUNT_NOT_REGISTERED = "ACCOUNT_NOT_REGISTERED"  # entered before 9c-2b-2 (no bank reference): enter it again
    ACCOUNT_FAILED = "ACCOUNT_FAILED"  # the bank refused a transfer to it: enter the account again


_L = PayoutLineStatus
# which line statuses a batch's lines may have (the verifier checks the same map in SQL)
BATCH_LINE_STATUS: dict[PayoutBatchStatus, frozenset[PayoutLineStatus]] = {
    PayoutBatchStatus.DRAFT: frozenset({_L.HELD}),
    PayoutBatchStatus.APPROVED: frozenset({_L.APPROVED, _L.SENDING, _L.PAID, _L.FAILED}),
    PayoutBatchStatus.COMPLETED: frozenset({_L.PAID, _L.FAILED}),
    PayoutBatchStatus.CANCELLED: frozenset({_L.REVERSED}),
    PayoutBatchStatus.EXPIRED: frozenset({_L.REVERSED}),
}
OPEN_LINE_STATUSES = frozenset({_L.APPROVED, _L.SENDING})  # the bank has not answered yet
GIVEN_BACK_LINE_STATUSES = frozenset({_L.FAILED, _L.REVERSED})  # exactly one PAYOUT_REVERSAL each


class PendingReason(StrEnum):
    """Why a finished delivery waits in rider_earnings_pending instead of the ledger."""

    NO_RATE_CARD = "NO_RATE_CARD"  # no card of the delivery's outlet was in force at its finished_at


# A FAILED delivery with one of these reasons is an attempt AT THE DOOR (the failed-attempt pay, with a fresh fix near
# the drop-off). VEHICLE_BREAKDOWN / OTHER never reached the door: no failed-attempt pay (an adjustment can grant it).
ATTEMPT_REASONS: frozenset[str] = frozenset(
    {"CUSTOMER_UNREACHABLE", "WRONG_ADDRESS", "CUSTOMER_REFUSED", "UNSAFE_LOCATION"}
)


# rate-card bounds (a typo guard; the API refuses anything outside)
RATE_BASE_MAX_PAISE = 100_000  # Rs 1,000 per delivery
RATE_PER_KM_MAX_PAISE = 10_000  # Rs 100 per km
RATE_INCLUDED_MAX_M = 50_000
ROAD_FACTOR_BP_RANGE = (10_000, 30_000)  # 1.0x .. 3.0x the straight line
STRAIGHT_MAX_M = 200_000  # a delivery 200 km from its outlet is bad data, not pay

EARNINGS_LIST_MAX = 200  # one page of a rider's earnings entries
REVIEW_LIST_MAX = 200  # one page of the outlet's open variances
ADJUSTMENT_LIST_MAX = 200
RATE_CARD_LIST_MAX = 50
REASON_MAX = 200

PENDING_BATCH_MAX = 500  # pending deliveries priced in one transaction (the card publish, one sweep step)

# 9c-2b-1: payouts
PAYOUT_BATCH_MAX_LINES = 500  # riders in one batch (more: draft again once this batch is decided; id order)
PAYOUT_LIST_MAX = 100  # one page of an outlet's batches / a rider's payout lines
PAYOUT_EXPIRE_MAX_BATCHES = 20  # expired drafts handled by one run of the job (each its own transaction)
IFSC_PATTERN = r"^[A-Z]{4}0[A-Z0-9]{6}$"  # the bank's branch code (RBI format)
ACCOUNT_NUMBER_PATTERN = r"^[0-9]{9,18}$"  # an Indian bank account number (validated, NEVER stored or logged)
HOLDER_NAME_MAX = 100
# 9c-2b-2: the bank
BANK_REF_MAX = 40  # a bank's beneficiary / transfer reference
BANK_FAILURE_CODE_MAX = 40
PAYOUT_SEND_MAX_LINES = 200  # lines one sender run claims (the rest: the next run)

# events on foodapp.delivery.events.v1, aggregate "rider" (aggregate_version = the rider row's version)
RIDER_EARNING_RECORDED = "RiderEarningRecorded"
RIDER_VARIANCE_RESOLVED = "RiderVarianceResolved"
RIDER_ADJUSTMENT_APPROVED = "RiderAdjustmentApproved"
# 9c-2b-1: aggregate "rider_payout_batch" (aggregate_version = the batch row's version); ids and amounts only
RIDER_PAYOUT_DRAFTED = "RiderPayoutDrafted"
RIDER_PAYOUT_APPROVED = "RiderPayoutApproved"  # 9c-2b-2's sender consumes it
RIDER_PAYOUT_CANCELLED = "RiderPayoutCancelled"  # cancelled or expired (`status` says which)
RIDER_PAYOUT_COMPLETED = "RiderPayoutCompleted"  # 9c-2b-2: the bank answered for every line (paid / failed counts)
