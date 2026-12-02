"""
PURPOSE:    COD cash enums and limits (Phase 9c-1, ADR 0043): the rider cash ledger's entry kinds, a collection's
            settlement state and proof, deposit modes, variance reasons and the events.
LAYER:      common / static_data
DEPENDS ON: stdlib only
USED BY:    modules.delivery (cash, models CHECKs, routers), migration 0045, scripts/verify_rider_cash.py, tests

RULES (the ledger, `rider_cash_ledger`):
  - every row is an EFFECT on the rider's stored balances: `amount_paise` on cash_in_hand (+ collected, - deposited,
    +/- variance), `shortfall_paise` on shortfall_open (a SETTLE that came up short). The stored balances are the
    sums of the rows (scripts/verify_rider_cash.py recounts them);
  - append-only (trigger): no DELETE, no TRUNCATE by the app role, and an UPDATE may only (a) flip a COLLECTION's
    settlement state HELD <-> DEPOSITED with the entry that settled it, or (b) blank a free-text note (erasure);
  - a mistake is corrected by a REVERSAL row (one per original, while the deposit's POS shift is still open), and
    after that shift closed by a maker-checker ADJUSTMENT (9c-2a); a shortfall is closed by RESOLUTION rows;
  - integer paise; ids and amounts only (no customer data; notes are length-capped and erasable).
"""

from __future__ import annotations

from enum import StrEnum


class RiderCashKind(StrEnum):
    COLLECTION = "COLLECTION"  # cash taken at the door for a COD delivery (+cash_in_hand)
    DEPOSIT = "DEPOSIT"  # cash handed in at the outlet, counted by a cashier (-cash_in_hand)
    VARIANCE = "VARIANCE"  # a SETTLE whose count differed from the balance (counted - expected)
    REVERSAL = "REVERSAL"  # undoes one DEPOSIT / VARIANCE row (the exact negative)
    # 9c-2a (ADR 0044)
    RESOLUTION = "RESOLUTION"  # a reviewer's decision on one VARIANCE (DEDUCT / WAIVE: -shortfall; CONFIRM: 0)
    ADJUSTMENT = "ADJUSTMENT"  # an approved correction of cash in hand after the deposit's POS shift closed


class SettlementState(StrEnum):
    """Where a COLLECTION's cash is: still with the rider, or settled into a drawer (a SETTLE deposit)."""

    HELD = "HELD"
    DEPOSITED = "DEPOSITED"


class CollectionProof(StrEnum):
    """How the handover behind a collection was proven."""

    CODE = "CODE"  # the customer's 4-digit delivery code
    DISPATCHER = "DISPATCHER"  # a dispatcher confirmed it (code locked / unusable), with a reason


class DepositMode(StrEnum):
    SETTLE = "SETTLE"  # the rider hands in everything: balance -> 0, any difference is a VARIANCE
    PARTIAL = "PARTIAL"  # some of it (0 < counted < balance): no variance, the rest stays with the rider


class VarianceReason(StrEnum):
    """Why a SETTLE's count differed from the rider's balance (required for any variance)."""

    COUNTING_ERROR = "COUNTING_ERROR"
    CHANGE_GIVEN = "CHANGE_GIVEN"  # the rider gave change out of their own pocket / kept change
    CUSTOMER_SHORT_PAID = "CUSTOMER_SHORT_PAID"
    CASH_LOST = "CASH_LOST"
    CASH_FOUND = "CASH_FOUND"  # an overage
    OTHER = "OTHER"


class VarianceDirection(StrEnum):
    SHORT = "SHORT"  # counted < balance: the difference is an open shortfall (9c-2a: DEDUCT / WAIVE resolves it)
    OVER = "OVER"  # counted > balance: recorded and flagged for review, never credited automatically


# Only these kinds may be reversed (a COLLECTION follows its delivery; a REVERSAL is final).
REVERSIBLE: frozenset[RiderCashKind] = frozenset({RiderCashKind.DEPOSIT, RiderCashKind.VARIANCE})

NOTE_MAX = 300  # free text on a ledger row (a variance / reversal / handover note): no customer details
CASH_LIST_MAX = 200  # one page of the outlet's riders holding cash, of a rider's entries, of today's entries
SHIFT_LIST_MAX = 50  # a rider's shifts with their cash figures
HELD_TOO_LONG_EVENT_MAX_RIDERS = 50  # rider ids per outlet in one RiderCashHeldTooLong alert (the count is exact)

# events on foodapp.delivery.events.v1, aggregate "rider" (aggregate_version = the rider row's version)
RIDER_CASH_DEPOSITED = "RiderCashDeposited"
RIDER_CASH_VARIANCE = "RiderCashVariance"
RIDER_CASH_REVERSED = "RiderCashReversed"
# aggregate "outlet": one capped alert per outlet per aging run (rider ids only)
RIDER_CASH_HELD_TOO_LONG = "RiderCashHeldTooLong"
