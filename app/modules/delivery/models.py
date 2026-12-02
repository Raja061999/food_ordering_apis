"""
PURPOSE:    Delivery persistence (Phase 9a, ADR 0040): riders (a staff member with the RIDER role who delivers for a
            home outlet), rider_shifts (on / off duty), rider_positions (each rider's LATEST position: the candidate
            search; the ping history is 9b's partitioned table), deliveries (an order's rider leg, its own State
            machine; a reattempt after a failure is a NEW row) and delivery_offers (one rider asked at a time).
LAYER:      modules / delivery (persistence)
DEPENDS ON: common.base.models, static_data.delivery, static_data.rider_cash, geoalchemy2
USED BY:    modules.delivery (states, strategies, dispatch, service, commands, routers, cash), migrations 0043 / 0045

RULES (enforced by the DATABASE):
  - one rider profile per staff account (uq_riders_admin_user); one open shift per rider (uq_rider_shifts_open);
  - a rider holds 0..max_active deliveries: CHECK active_count (kept under the rider row lock);
  - one ACTIVE delivery per order (uq_deliveries_order_active: dispatch loop vs dispatcher vs a duplicate event);
  - one PENDING offer per delivery and per rider (uq_delivery_offers_delivery_pending / _rider_pending);
  - a delivery with a rider is ACCEPTED or later; UNASSIGNED / OFFERED have none (CHECK rider_matches_status);
  - 9c-1: a rider's COD balances never go negative (CHECKs); one COLLECTION per delivery, one REVERSAL per original;
    rider_cash_ledger is append-only (trigger, migration 0045).
  - 9c-2a: the earnings balance never goes negative; one EARNING per delivery (UNIQUE (delivery_id, kind)), one
    ledger row per approved
    adjustment, one DEDUCTION per resolution; rider_earnings_ledger and rider_rate_cards are append-only; a variance
    is resolved by someone other than its cashier and its rider, never past its shortfall (trigger, migration 0046);
    an adjustment is decided by someone other than its requester and its rider (CHECK four_eyes / not_the_rider).
  - 9c-2b-1 (migration 0047): every ledger row carries the rider's pay period, stamped by a trigger from the rider
    row; one PAYOUT and at most one PAYOUT_REVERSAL per payout line; one DRAFT batch per outlet; a batch is approved
    by someone other than its drafter (CHECK four_eyes); a payout account is never set by its rider and never holds
    the full account number (IFSC + last 4 digits only).
PII: rider positions are personal data (a person's location): served only to dispatchers of the rider's outlet and,
     in 9b, to the customer of the delivery being carried. Never logged.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from geoalchemy2 import Geography
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.common.static_data.delivery import (
    ACTIVE_DELIVERY,
    RIDER_HOLDING,
    ConfirmReason,
    DeliveryStatus,
    FailReason,
    KycStatus,
    OfferOutcome,
    Vehicle,
)
from app.common.static_data.rider_cash import (
    NOTE_MAX,
    CollectionProof,
    RiderCashKind,
    SettlementState,
    VarianceReason,
)
from app.common.static_data.rider_pay import (
    BANK_FAILURE_CODE_MAX,
    BANK_REF_MAX,
    HOLDER_NAME_MAX,
    IFSC_PATTERN,
    REASON_MAX,
    AdjustmentStatus,
    AdjustmentTarget,
    EarningKind,
    PayoutBatchStatus,
    PayoutLineStatus,
    PendingReason,
    Resolution,
)
from app.modules.media.models import FileUpload  # noqa: F401 - 9c-3: the FK target must be in every process's metadata


def _in(column: str, values: Any) -> str:
    return f"{column} IN ('" + "', '".join(sorted(str(v) for v in values)) + "')"


ACTIVE_SQL = _in("status", ACTIVE_DELIVERY)
HOLDING_SQL = _in("status", RIDER_HOLDING)


class Rider(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """A staff account (role RIDER) that delivers for its home outlet."""

    __tablename__ = "riders"

    admin_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id"), nullable=False)
    home_outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    vehicle: Mapped[str] = mapped_column(String(10), nullable=False, default=Vehicle.MOTORBIKE)
    kyc_status: Mapped[str] = mapped_column(String(10), nullable=False, default=KycStatus.PENDING)
    max_active: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2, server_default="2")
    active_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    on_duty: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # 9c-1 (ADR 0043): stored COD balances = the sums of rider_cash_ledger (verify_rider_cash recounts them).
    # Changed ONLY under this row's lock, in the transaction that writes the ledger row(s).
    cash_in_hand_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    shortfall_open_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    cash_held_since: Mapped[datetime | None] = mapped_column(default=None)  # 0 -> >0 sets it, back to 0 clears it
    cash_hold_alerted_at: Mapped[datetime | None] = mapped_column(default=None)  # the aging job's once-per-holding
    # 9c-2a (ADR 0044): the stored earnings balance = the sum of rider_earnings_ledger; the pay period's EARNING and
    # DEDUCTION totals (the deduction cap; 9c-2b's payout starts a new period). Same rule: only under this row's lock.
    earnings_balance_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    earned_period_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    deducted_period_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    # 9c-2b-1 (ADR 0045): the current pay period's NUMBER (from 1); a payout draft closes it (+1, both totals -> 0).
    # The ledger trigger copies it onto every new row, so "this period's rows" never depends on a timestamp.
    pay_period: Mapped[int] = mapped_column(nullable=False, default=1, server_default="1")

    __table_args__ = (
        CheckConstraint(_in("vehicle", Vehicle), name="vehicle"),
        CheckConstraint(_in("kyc_status", KycStatus), name="kyc_status"),
        CheckConstraint("max_active BETWEEN 1 AND 5", name="max_active_range"),
        # RULE: capacity. Changed only under the rider row lock (accept / assign / finish), so this never trips in
        # practice: it is the backstop that turns a bug into an error instead of an overloaded rider.
        CheckConstraint("active_count BETWEEN 0 AND max_active", name="active_count_range"),
        CheckConstraint("NOT on_duty OR (is_active AND kyc_status = 'VERIFIED')", name="on_duty_eligible"),
        Index("uq_riders_admin_user", "admin_user_id", unique=True),
        # PERF: an outlet's riders (dispatcher list, the candidate search: on duty with room is filtered on it).
        Index("ix_riders_home_outlet", "home_outlet_id"),
        # 9c-1: the balances never go negative; "held since" exists exactly while cash is held
        CheckConstraint("cash_in_hand_paise >= 0", name="cash_in_hand_non_negative"),
        CheckConstraint("shortfall_open_paise >= 0", name="shortfall_non_negative"),
        CheckConstraint("(cash_in_hand_paise > 0) = (cash_held_since IS NOT NULL)", name="cash_held_since_matches"),
        CheckConstraint("cash_hold_alerted_at IS NULL OR cash_held_since IS NOT NULL", name="cash_alert_while_held"),
        # 9c-2a: earnings never go negative; a period never deducts more than it earned
        CheckConstraint("earnings_balance_paise >= 0", name="earnings_non_negative"),
        CheckConstraint("earned_period_paise >= 0", name="earned_period_non_negative"),
        CheckConstraint("deducted_period_paise BETWEEN 0 AND earned_period_paise", name="deducted_within_earned"),
        CheckConstraint("pay_period >= 1", name="pay_period_positive"),  # 9c-2b-1
        # PERF: an outlet's riders holding cash, most first (keyset page): tiny, only riders with cash.
        Index(
            "ix_riders_holding_cash",
            "home_outlet_id",
            text("cash_in_hand_paise DESC"),
            "id",
            postgresql_where=text("cash_in_hand_paise > 0"),
        ),
        # PERF: the hourly aging job: riders holding cash, not alerted yet, oldest first.
        Index(
            "ix_riders_cash_aging",
            "cash_held_since",
            postgresql_where=text("cash_held_since IS NOT NULL AND cash_hold_alerted_at IS NULL"),
        ),
    )


class RiderShift(UUIDPrimaryKeyMixin, Base):
    """A rider's duty period (on duty from started_at until ended_at)."""

    __tablename__ = "rider_shifts"

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="ended_after_start"),
        # RULE: one open shift per rider (a double "start" -> 409, never two shifts).
        Index("uq_rider_shifts_open", "rider_id", unique=True, postgresql_where=text("ended_at IS NULL")),
        # PERF: a rider's shifts, newest first (history / 9c settlement).
        Index("ix_rider_shifts_rider", "rider_id", text("started_at DESC")),
    )


class RiderPosition(Base):
    """A rider's LATEST known position (newest `recorded_at` wins; the history is 9b's)."""

    __tablename__ = "rider_positions"

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), primary_key=True)
    location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False, info={"pii": True}
    )
    # precision 12 of `location` (a prefix = its cell). No index: the pre-filter is a FILTER on the GiST scan (EXPLAIN
    # in ADR 0040: it did not beat GiST alone), and an index would tax every position write.
    geohash: Mapped[str] = mapped_column(String(12), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(nullable=False)  # the device's clock (bounded on write)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("geohash ~ '^[0-9b-hjkmnp-z]{12}$'", name="geohash_format"),
        # PERF: nearest riders (ST_DWithin + KNN <->).
        Index("ix_rider_positions_location", "location", postgresql_using="gist"),
    )


class Delivery(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """One rider leg of a DELIVERY order. A failed attempt stays FAILED; a reattempt is a new row (attempt + 1)."""

    __tablename__ = "deliveries"

    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=DeliveryStatus.UNASSIGNED)
    rider_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("riders.id"), default=None)
    assigned_at: Mapped[datetime | None] = mapped_column(default=None)
    picked_up_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)  # DELIVERED / FAILED / CANCELLED
    otp_attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    fail_reason: Mapped[str | None] = mapped_column(String(24), default=None)
    note: Mapped[str | None] = mapped_column(String(300), default=None)  # failure note / cancel reason (no PII)
    cod_due_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")  # cash to collect
    # 9c-2a: the pay facts, measured ONCE in the finishing UPDATE (handover._finish) and never changed afterwards, so
    # a moved outlet or an edited address can never re-price a delivery. NULL = finished before 9c-2a (never paid).
    straight_m: Mapped[int | None] = mapped_column(
        default=None
    )  # outlet -> drop-off, geodesic metres (DELIVERED/FAILED)
    attempt_m: Mapped[int | None] = mapped_column(default=None)  # FAILED: rider's fresh fix -> drop-off (NULL: no fix)
    attempt_proven: Mapped[bool | None] = mapped_column(default=None)  # FAILED: an attempt at the door was proven
    # 9c-3: the rider's handover / doorstep photo (optional; one per delivery; claimed by ONE conditional UPDATE)
    photo_upload_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("file_uploads.id"), default=None)

    __table_args__ = (
        CheckConstraint(_in("status", DeliveryStatus), name="status"),
        CheckConstraint(f"fail_reason IS NULL OR {_in('fail_reason', FailReason)}", name="fail_reason"),
        CheckConstraint("attempt >= 1", name="attempt_positive"),
        CheckConstraint("cod_due_paise >= 0", name="cod_due_non_negative"),
        CheckConstraint("otp_attempts >= 0", name="otp_attempts_non_negative"),
        CheckConstraint(
            "(status IN ('UNASSIGNED', 'OFFERED') AND rider_id IS NULL)"
            " OR (status IN ('ACCEPTED', 'PICKED_UP', 'DELIVERED', 'FAILED') AND rider_id IS NOT NULL)"
            " OR status = 'CANCELLED'",
            name="rider_matches_status",
        ),
        CheckConstraint("(status = 'FAILED') = (fail_reason IS NOT NULL)", name="failed_has_reason"),
        CheckConstraint("straight_m IS NULL OR straight_m >= 0", name="straight_non_negative"),
        CheckConstraint("attempt_m IS NULL OR attempt_m >= 0", name="attempt_non_negative"),
        CheckConstraint(
            "(attempt_proven IS NULL OR status = 'FAILED') AND (attempt_m IS NULL OR attempt_proven IS NOT NULL)",
            name="attempt_only_failed",
        ),
        CheckConstraint("photo_upload_id IS NULL OR rider_id IS NOT NULL", name="photo_has_rider"),
        # RULE: one ACTIVE delivery per order.
        Index("uq_deliveries_order_active", "order_id", unique=True, postgresql_where=text(ACTIVE_SQL)),
        Index("uq_deliveries_order_attempt", "order_id", "attempt", unique=True),
        # PERF: the dispatch queue (SKIP LOCKED): an outlet-agnostic scan of UNASSIGNED, oldest first.
        Index("ix_deliveries_unassigned", "created_at", postgresql_where=text("status = 'UNASSIGNED'")),
        # PERF: a rider's current deliveries; least-load counts.
        Index("ix_deliveries_rider_holding", "rider_id", postgresql_where=text(HOLDING_SQL)),
        # PERF: an outlet's dispatcher board (active deliveries, newest first).
        Index("ix_deliveries_outlet_active", "outlet_id", text("created_at DESC"), postgresql_where=text(ACTIVE_SQL)),
        # RULE (9c-3): an upload is the photo of at most one delivery; PERF: the purge job's join from the upload.
        Index(
            "uq_deliveries_photo_upload",
            "photo_upload_id",
            unique=True,
            postgresql_where=text("photo_upload_id IS NOT NULL"),
        ),
    )


class DeliveryOffer(UUIDPrimaryKeyMixin, Base):
    """One rider asked to take one delivery, until `expires_at` (DB clock)."""

    __tablename__ = "delivery_offers"

    delivery_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("deliveries.id"), nullable=False)
    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    offered_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False, default=OfferOutcome.PENDING)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint(_in("outcome", OfferOutcome), name="outcome"),
        CheckConstraint("expires_at > offered_at", name="expires_after_offer"),
        CheckConstraint("(outcome = 'PENDING') = (decided_at IS NULL)", name="decided_when_not_pending"),
        # RULE: one pending offer per delivery, and per rider.
        Index(
            "uq_delivery_offers_delivery_pending",
            "delivery_id",
            unique=True,
            postgresql_where=text("outcome = 'PENDING'"),
        ),
        Index(
            "uq_delivery_offers_rider_pending", "rider_id", unique=True, postgresql_where=text("outcome = 'PENDING'")
        ),
        # PERF: expiry sweep (pending offers by deadline); "never ask this rider again for this delivery".
        Index("ix_delivery_offers_expiry", "expires_at", postgresql_where=text("outcome = 'PENDING'")),
        Index("ix_delivery_offers_delivery_rider", "delivery_id", "rider_id"),
    )


_KIND = _in("kind", RiderCashKind)
_STATE = _in("settlement_state", SettlementState)
_PROOF = _in("proof", CollectionProof)
_REASONS = sorted({*VarianceReason, *ConfirmReason})
_RESOLUTION = _in("resolution", Resolution)


class RiderCashEntry(UUIDPrimaryKeyMixin, Base):
    """
    9c-1 (ADR 0043): one effect on a rider's COD balances. APPEND-ONLY (trigger rider_cash_ledger_guard): the only
    UPDATEs allowed are a COLLECTION's settlement flip (HELD <-> DEPOSITED with `settled_by_id`) and blanking `note`
    (erasure). amount_paise = the change of cash_in_hand; shortfall_paise = the change of shortfall_open.
    """

    __tablename__ = "rider_cash_ledger"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - created_at via the INSERT RETURNING

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)  # the rider's home outlet
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    amount_paise: Mapped[int] = mapped_column(nullable=False)  # signed: the effect on cash_in_hand
    shortfall_paise: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")  # effect on shortfall
    # COLLECTION: the delivery and order it came from, how the handover was proven, where the cash is now
    delivery_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("deliveries.id"), default=None)
    order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id"), default=None)
    proof: Mapped[str | None] = mapped_column(String(12), default=None)
    settlement_state: Mapped[str | None] = mapped_column(String(10), default=None)
    settled_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_cash_ledger.id"), default=None)
    # DEPOSIT / VARIANCE / REVERSAL: the drawer it went into / came out of; VARIANCE: its DEPOSIT (if any)
    pos_shift_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("pos_shifts.id"), default=None)
    related_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_cash_ledger.id"), default=None)
    reverses_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_cash_ledger.id"), default=None)
    reason_code: Mapped[str | None] = mapped_column(String(32), default=None)
    note: Mapped[str | None] = mapped_column(String(NOTE_MAX), default=None, info={"pii": True})  # free text: erasable
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    actor_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # who recorded it (rider / dispatcher / cashier)
    # 9c-2a: RESOLUTION: the decision (related_id = the VARIANCE); ADJUSTMENT: the approved request
    resolution: Mapped[str | None] = mapped_column(String(8), default=None)
    adjustment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_adjustments.id"), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_KIND, name="kind"),
        CheckConstraint(f"settlement_state IS NULL OR {_STATE}", name="settlement_state"),
        CheckConstraint(f"proof IS NULL OR {_PROOF}", name="proof"),
        CheckConstraint(f"reason_code IS NULL OR {_in('reason_code', _REASONS)}", name="reason_code"),
        # the shape of each kind (amount signs, the links it must / must not have)
        CheckConstraint(
            "(kind = 'COLLECTION') = (delivery_id IS NOT NULL AND order_id IS NOT NULL AND proof IS NOT NULL"
            " AND settlement_state IS NOT NULL)",
            name="collection_shape",
        ),
        CheckConstraint("kind <> 'COLLECTION' OR (amount_paise > 0 AND shortfall_paise = 0)", name="collection_amount"),
        CheckConstraint(
            "kind <> 'DEPOSIT' OR (amount_paise < 0 AND shortfall_paise = 0 AND pos_shift_id IS NOT NULL)",
            name="deposit_amount",
        ),
        CheckConstraint(
            "kind <> 'VARIANCE' OR (amount_paise <> 0 AND shortfall_paise = greatest(-amount_paise, 0)"
            " AND reason_code IS NOT NULL AND pos_shift_id IS NOT NULL)",
            name="variance_amount",
        ),
        CheckConstraint("(kind = 'REVERSAL') = (reverses_id IS NOT NULL)", name="reversal_shape"),
        CheckConstraint("(settlement_state = 'DEPOSITED') = (settled_by_id IS NOT NULL)", name="settled_by_matches"),
        # 9c-2a: a RESOLUTION moves only the shortfall (DEDUCT / WAIVE down, CONFIRM nothing) and names its variance;
        # an ADJUSTMENT moves only cash in hand and names its approved request
        CheckConstraint(f"resolution IS NULL OR {_RESOLUTION}", name="resolution"),
        CheckConstraint("(kind = 'RESOLUTION') = (resolution IS NOT NULL)", name="resolution_shape"),
        CheckConstraint(
            "kind <> 'RESOLUTION' OR (amount_paise = 0 AND related_id IS NOT NULL"
            " AND (resolution = 'CONFIRM') = (shortfall_paise = 0) AND shortfall_paise <= 0)",
            name="resolution_amount",
        ),
        CheckConstraint("(kind = 'ADJUSTMENT') = (adjustment_id IS NOT NULL)", name="adjustment_shape"),
        CheckConstraint(
            "kind <> 'ADJUSTMENT' OR (amount_paise <> 0 AND shortfall_paise = 0)", name="adjustment_amount"
        ),
        # RULE: one collection per delivery (a replayed deliver cannot collect twice); one reversal per original.
        Index(
            "uq_rider_cash_ledger_collection", "delivery_id", unique=True, postgresql_where=text("kind = 'COLLECTION'")
        ),
        Index(
            "uq_rider_cash_ledger_reverses",
            "reverses_id",
            unique=True,
            postgresql_where=text("reverses_id IS NOT NULL"),
        ),
        # PERF: a rider's entries by time (reads, per-shift sums, the recount); the HELD collections a SETTLE flips.
        Index("ix_rider_cash_ledger_rider", "rider_id", "created_at"),
        Index("ix_rider_cash_ledger_held", "rider_id", postgresql_where=text("settlement_state = 'HELD'")),
        # PERF + FK: the collections a settle flipped (a reversal flips them back); a drawer's deposits; variance links.
        Index("ix_rider_cash_ledger_settled_by", "settled_by_id", postgresql_where=text("settled_by_id IS NOT NULL")),
        Index("ix_rider_cash_ledger_shift", "pos_shift_id", postgresql_where=text("pos_shift_id IS NOT NULL")),
        Index("ix_rider_cash_ledger_related", "related_id", postgresql_where=text("related_id IS NOT NULL")),
        Index("ix_rider_cash_ledger_order", "order_id", postgresql_where=text("order_id IS NOT NULL")),
        Index("ix_rider_cash_ledger_outlet", "outlet_id", "created_at"),
        # 9c-2a: the outlet's review queue scans only its variances (rare rows); one ledger row per adjustment
        Index(
            "ix_rider_cash_ledger_variances",
            "outlet_id",
            "created_at",
            postgresql_where=text("kind = 'VARIANCE'"),
        ),
        Index(
            "uq_rider_cash_ledger_adjustment",
            "adjustment_id",
            unique=True,
            postgresql_where=text("adjustment_id IS NOT NULL"),
        ),
    )


class RiderLocation(Base):
    """
    9b-1: one GPS fix of a rider (the history; the LATEST is rider_positions). Monthly RANGE partitions on
    `recorded_at` (UTC months, named rider_locations_yYYYYmMM), created ahead / dropped after
    RIDER_LOCATION_RETENTION_DAYS by the `delivery.location_partitions` job (SQL functions in migration 0044).
    A repeated (rider, device timestamp) is the same fix: the PK makes a retried batch harmless.
    """

    __tablename__ = "rider_locations"

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), primary_key=True)
    recorded_at: Mapped[datetime] = mapped_column(primary_key=True)  # the device's time of the fix (partition key)
    location: Mapped[Any] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False, info={"pii": True}
    )
    accuracy_m: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    speed_kmh: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    received_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("accuracy_m IS NULL OR accuracy_m BETWEEN 0 AND 10000", name="accuracy_range"),
        CheckConstraint("speed_kmh IS NULL OR speed_kmh BETWEEN 0 AND 300", name="speed_range"),
        # PERF: time-range scans and retention on an append-only, time-ordered table: BRIN (tiny, SPEC 2.5). The PK
        # (rider_id, recorded_at) serves "this rider between t1 and t2" (a delivery's track) with partition pruning.
        # autosummarize: ranges filled AFTER the index exists are unsummarized (they always match) until something
        # summarizes them; on an append-only table that is exactly the recent data. Found by EXPLAIN (ADR 0041).
        Index(
            "ix_rider_locations_recorded_brin",
            "recorded_at",
            postgresql_using="brin",
            postgresql_with={"autosummarize": "on"},
        ),
        {"postgresql_partition_by": "RANGE (recorded_at)"},
    )


# ================================================================================ 9c-2a: rider pay (ADR 0044)
class RiderRateCard(UUIDPrimaryKeyMixin, Base):
    """
    An outlet's rider pay terms from `effective_from` (DB clock) until the next card. NEVER edited (trigger): a change
    is a new card, so every recorded EARNING can be recomputed from the card it names.
    """

    __tablename__ = "rider_rate_cards"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - created_at via the INSERT RETURNING

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    effective_from: Mapped[datetime] = mapped_column(nullable=False)
    base_paise: Mapped[int] = mapped_column(nullable=False)  # per delivered order
    per_km_paise: Mapped[int] = mapped_column(nullable=False)  # per road km beyond included_m
    included_m: Mapped[int] = mapped_column(nullable=False)  # road metres covered by the base
    failed_attempt_paise: Mapped[int] = mapped_column(nullable=False)  # a failed delivery (rider rode out and back)
    road_factor_bp: Mapped[int] = mapped_column(Integer, nullable=False)  # road / straight line, basis points
    created_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("base_paise BETWEEN 0 AND 100000", name="base_range"),
        CheckConstraint("per_km_paise BETWEEN 0 AND 10000", name="per_km_range"),
        CheckConstraint("included_m BETWEEN 0 AND 50000", name="included_range"),
        CheckConstraint("failed_attempt_paise BETWEEN 0 AND 100000", name="failed_attempt_range"),
        CheckConstraint("road_factor_bp BETWEEN 10000 AND 30000", name="road_factor_range"),
        # RULE + PERF: one card per instant per outlet; "the card in force at t" = one backward probe of this index
        Index("uq_rider_rate_cards_outlet_from", "outlet_id", "effective_from", unique=True),
    )


_EKIND = _in("kind", EarningKind)


class RiderEarningEntry(UUIDPrimaryKeyMixin, Base):
    """
    One effect on a rider's earnings balance (APPEND-ONLY: trigger rider_earnings_ledger_guard refuses any UPDATE /
    DELETE). EARNING: one per delivery (UNIQUE (delivery_id, kind)), priced by `rate_card_id` (ALWAYS set: a
    delivery with no card in force waits in rider_earnings_pending instead) from the delivery's stored `straight_m`;
    `breakdown` keeps every input. DEDUCTION: one per cash RESOLUTION (DEDUCT). ADJUSTMENT: one per approved request.
    9c-2b-1: PAYOUT (negative, one per payout line) and PAYOUT_REVERSAL (positive, at most one per line). `pay_period`
    is stamped by the BEFORE INSERT trigger rider_earnings_ledger_period from the rider row (whatever the app sends).
    """

    __tablename__ = "rider_earnings_ledger"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - created_at via the INSERT RETURNING

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)  # the rider's home outlet
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_paise: Mapped[int] = mapped_column(nullable=False)  # signed: the effect on earnings_balance
    delivery_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("deliveries.id"), default=None)
    rate_card_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_rate_cards.id"), default=None)
    straight_m: Mapped[int | None] = mapped_column(default=None)  # outlet -> drop-off, straight line, metres
    breakdown: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)  # the pay's parts (display)
    cash_entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_cash_ledger.id"), default=None)
    adjustment_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("rider_adjustments.id"), default=None)
    payout_line_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("rider_payout_lines.id", use_alter=True), default=None
    )  # 9c-2b-1: PAYOUT / PAYOUT_REVERSAL
    # NULL = the rider-earnings consumer (EARNING) or the payout expiry job (PAYOUT_REVERSAL)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    pay_period: Mapped[int] = mapped_column(nullable=False, server_default=FetchedValue())  # the trigger's stamp
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_EKIND, name="kind"),
        CheckConstraint("(kind = 'EARNING') = (delivery_id IS NOT NULL)", name="earning_shape"),
        CheckConstraint(
            "kind <> 'EARNING' OR (amount_paise >= 0 AND breakdown IS NOT NULL AND straight_m IS NOT NULL"
            " AND rate_card_id IS NOT NULL)",
            name="earning_amount",
        ),
        CheckConstraint("straight_m IS NULL OR straight_m BETWEEN 0 AND 200000", name="straight_range"),
        CheckConstraint("(kind = 'DEDUCTION') = (cash_entry_id IS NOT NULL)", name="deduction_shape"),
        CheckConstraint("kind <> 'DEDUCTION' OR amount_paise < 0", name="deduction_amount"),
        CheckConstraint("(kind = 'ADJUSTMENT') = (adjustment_id IS NOT NULL)", name="adjustment_shape"),
        CheckConstraint("kind <> 'ADJUSTMENT' OR amount_paise <> 0", name="adjustment_amount"),
        CheckConstraint("kind IN ('EARNING', 'PAYOUT_REVERSAL') OR actor_id IS NOT NULL", name="actor_unless_earning"),
        CheckConstraint("(kind IN ('PAYOUT', 'PAYOUT_REVERSAL')) = (payout_line_id IS NOT NULL)", name="payout_shape"),
        CheckConstraint(
            "(kind <> 'PAYOUT' OR amount_paise < 0) AND (kind <> 'PAYOUT_REVERSAL' OR amount_paise > 0)",
            name="payout_amount",
        ),
        # RULE: a delivery is paid once: an at-least-once consumer can never pay twice, even without its dedupe
        # marker (delivery_id is set only on EARNING rows, CHECK earning_shape); one row per resolution / adjustment
        UniqueConstraint("delivery_id", "kind", name="uq_rider_earnings_ledger_delivery_kind"),
        Index(
            "uq_rider_earnings_ledger_cash_entry",
            "cash_entry_id",
            unique=True,
            postgresql_where=text("cash_entry_id IS NOT NULL"),
        ),
        Index(
            "uq_rider_earnings_ledger_adjustment",
            "adjustment_id",
            unique=True,
            postgresql_where=text("adjustment_id IS NOT NULL"),
        ),
        # RULE (9c-2b-1): a payout line takes the money once and gives it back at most once
        Index(
            "uq_rider_earnings_ledger_payout_line",
            "payout_line_id",
            "kind",
            unique=True,
            postgresql_where=text("payout_line_id IS NOT NULL"),
        ),
        # PERF: a rider's entries by time (reads, today / week sums, the recount); an outlet's; FK of the card
        Index("ix_rider_earnings_ledger_rider", "rider_id", "created_at"),
        Index("ix_rider_earnings_ledger_outlet", "outlet_id", "created_at"),
        Index("ix_rider_earnings_ledger_rate_card", "rate_card_id", postgresql_where=text("rate_card_id IS NOT NULL")),
    )


class RiderEarningPending(Base):
    """
    A finished delivery that could not be priced yet (no rate card of its outlet in force at its finished_at). MUTABLE
    on purpose (the ledger is not): the row is DELETED in the transaction that writes the delivery's EARNING (a card
    publish covering it, or the pending sweep). Nothing about the rider's balances changes while it waits.
    """

    __tablename__ = "rider_earnings_pending"

    delivery_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("deliveries.id"), primary_key=True)
    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)  # the DELIVERY's outlet
    finished_at: Mapped[datetime] = mapped_column(nullable=False)  # copied: which card would cover it
    reason: Mapped[str] = mapped_column(String(16), nullable=False, default=PendingReason.NO_RATE_CARD)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint(_in("reason", PendingReason), name="reason"),
        # PERF: a card publish / the sweep prices an outlet's waiting deliveries, oldest first
        Index("ix_rider_earnings_pending_outlet", "outlet_id", "finished_at"),
        Index("ix_rider_earnings_pending_rider", "rider_id"),  # FK
    )


class RiderAdjustment(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    A correction of a rider's CASH in hand (after the deposit's POS shift closed) or EARNINGS: requested by one
    person, approved or rejected by ANOTHER, never by the rider (CHECKs four_eyes / not_the_rider). Approval writes
    exactly one ledger row in the target's ledger (UNIQUE adjustment_id there).
    """

    __tablename__ = "rider_adjustments"

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)  # the rider's home outlet
    rider_admin_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # copied: the DB's "not the rider" CHECK
    target: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_paise: Mapped[int] = mapped_column(nullable=False)  # signed: the effect on the target balance
    reason: Mapped[str] = mapped_column(String(REASON_MAX), nullable=False)
    related_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("rider_cash_ledger.id", use_alter=True), default=None
    )  # the cash entry being corrected (optional)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=AdjustmentStatus.REQUESTED)
    requested_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)  # APPROVED / REJECTED / EXPIRED
    expires_at: Mapped[datetime] = mapped_column(nullable=False)  # request time + RIDER_ADJUSTMENT_EXPIRY_DAYS

    __table_args__ = (
        CheckConstraint(_in("target", AdjustmentTarget), name="target"),
        CheckConstraint(_in("status", AdjustmentStatus), name="status"),
        CheckConstraint("amount_paise <> 0", name="amount_nonzero"),
        CheckConstraint(
            "(status IN ('APPROVED', 'REJECTED')) = (decided_by IS NOT NULL)"
            " AND (status = 'REQUESTED') = (decided_at IS NULL)",
            name="decided_shape",
        ),
        # RULE: maker-checker in the database: the decider is never the requester, and the rider is neither
        CheckConstraint("decided_by IS NULL OR decided_by <> requested_by", name="four_eyes"),
        CheckConstraint(
            "requested_by <> rider_admin_user_id AND (decided_by IS NULL OR decided_by <> rider_admin_user_id)",
            name="not_the_rider",
        ),
        # PERF: the outlet's approval queue (tiny: REQUESTED only); a rider's adjustments; FK of the corrected entry
        Index("ix_rider_adjustments_pending", "outlet_id", "created_at", postgresql_where=text("status = 'REQUESTED'")),
        Index("ix_rider_adjustments_rider", "rider_id", "created_at"),
        Index("ix_rider_adjustments_expiry", "expires_at", postgresql_where=text("status = 'REQUESTED'")),
        Index(
            "ix_rider_adjustments_related_entry",
            "related_entry_id",
            postgresql_where=text("related_entry_id IS NOT NULL"),
        ),
    )

    def decide(self, status: AdjustmentStatus, decided_by: uuid.UUID) -> None:
        """REQUESTED -> APPROVED / REJECTED, once (the caller holds the row lock and checked four eyes). EXPIRED is the
        expiry job's set-based UPDATE (settlement.expire_adjustments), never a person's decision."""
        if self.status != AdjustmentStatus.REQUESTED or status not in (
            AdjustmentStatus.APPROVED,
            AdjustmentStatus.REJECTED,
        ):
            raise ValueError(f"an adjustment is decided once: {self.status} -> {status}")
        self.status = status.value
        self.decided_by = decided_by
        self.decided_at = func.now()  # the DB clock


# ================================================================================ 9c-2b-1: payouts (ADR 0045)
class RiderPayoutAccount(TimestampMixin, OptimisticLockMixin, Base):
    """
    Where a rider's payouts go: the IFSC, the holder's name and the LAST 4 DIGITS only. The full account number is
    validated on the way in and never stored or logged: 9c-2b-2 hands it ONCE to the bank (beneficiary registration)
    and keeps the bank's `beneficiary_ref`. Set by staff, never by the rider (CHECK not_the_rider); `changed_at` starts
    the payout hold. `failed_at`: the bank refused a transfer to it (drafts skip it until it is entered again).
    PII: the holder's name is personal data (never logged; not in the audit snapshot).
    """

    __tablename__ = "rider_payout_accounts"  # written by one upsert (payouts.set_account), re-read after it

    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), primary_key=True)
    rider_admin_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # copied: the "not the rider" CHECK
    holder_name: Mapped[str] = mapped_column(String(HOLDER_NAME_MAX), nullable=False)
    ifsc: Mapped[str] = mapped_column(String(11), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    changed_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    changed_at: Mapped[datetime] = mapped_column(nullable=False, server_default=text("now()"))
    # 9c-2b-2: NULL = entered before the bank step (nothing to pay it with: enter it again)
    beneficiary_ref: Mapped[str | None] = mapped_column(String(BANK_REF_MAX), default=None)
    failed_at: Mapped[datetime | None] = mapped_column(default=None)  # a transfer to it FAILED (cleared by a new set)
    failure_code: Mapped[str | None] = mapped_column(String(BANK_FAILURE_CODE_MAX), default=None)

    __table_args__ = (
        CheckConstraint("(failed_at IS NULL) = (failure_code IS NULL)", name="failure_shape"),
        CheckConstraint(f"ifsc ~ '{IFSC_PATTERN}'", name="ifsc_format"),
        CheckConstraint("last4 ~ '^[0-9]{4}$'", name="last4_format"),
        CheckConstraint(f"char_length(holder_name) BETWEEN 2 AND {HOLDER_NAME_MAX}", name="holder_name_length"),
        # RULE: a rider never points their own payouts somewhere else
        CheckConstraint("changed_by <> rider_admin_user_id", name="not_the_rider"),
    )


_BSTATUS = _in("status", PayoutBatchStatus)
_LSTATUS = _in("status", PayoutLineStatus)
# the batch CHECKs (migration 0048 writes the same strings: a unit test pins them)
DECIDED_SHAPE = (
    "(status = 'DRAFT') = (decided_at IS NULL)"
    " AND (status IN ('APPROVED', 'CANCELLED', 'COMPLETED')) = (decided_by IS NOT NULL)"
)
FOUR_EYES = "status NOT IN ('APPROVED', 'COMPLETED') OR decided_by <> created_by"
SETTLED_SHAPE = (
    "paid_count >= 0 AND failed_count >= 0 AND paid_paise >= 0 AND failed_paise >= 0"
    " AND paid_count + failed_count <= line_count AND paid_paise + failed_paise <= total_paise"
    " AND (status = 'COMPLETED') = (completed_at IS NOT NULL)"
    " AND (status <> 'COMPLETED' OR (paid_count + failed_count = line_count AND paid_paise + failed_paise ="
    " total_paise))"
)
# the line CHECKs (9c-2b-2)
LINE_SENT_SHAPE = "status NOT IN ('SENDING', 'PAID') OR (beneficiary_ref IS NOT NULL AND sent_at IS NOT NULL)"
LINE_PAID_SHAPE = (
    "(status IN ('FAILED', 'PAID')) = (settled_at IS NOT NULL) AND (status <> 'PAID' OR bank_ref IS NOT NULL)"
)
LINE_FAILED_SHAPE = "(status = 'FAILED') = (failure_code IS NOT NULL)"


class RiderPayoutBatch(UUIDPrimaryKeyMixin, TimestampMixin, OptimisticLockMixin, Base):
    """
    An outlet's payout run: drafted by one person (the riders' balances are taken at once, a PAYOUT row per line),
    approved by ANOTHER (CHECK four_eyes), or cancelled / expired (every line's money given back). One DRAFT per
    outlet at a time (uq_rider_payout_batches_outlet_draft). The totals are the lines' sums (the verifier recounts).
    9c-2b-2: APPROVED -> COMPLETED once the bank answered for every line (paid_* / failed_* count them).
    """

    __tablename__ = "rider_payout_batches"

    outlet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("outlets.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=PayoutBatchStatus.DRAFT)
    total_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    line_count: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    created_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(default=None)  # APPROVED / CANCELLED (EXPIRED: nobody)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)  # draft time + RIDER_PAYOUT_DRAFT_EXPIRY_HOURS
    note: Mapped[str | None] = mapped_column(String(REASON_MAX), default=None)  # why it was cancelled
    # 9c-2b-2: what the bank answered so far
    paid_count: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    paid_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    failed_count: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    failed_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    completed_at: Mapped[datetime | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint(_BSTATUS, name="status"),
        CheckConstraint("total_paise >= 0 AND line_count >= 0", name="totals_non_negative"),
        CheckConstraint(DECIDED_SHAPE, name="decided_shape"),
        # RULE: maker-checker in the database: the approver is never the drafter (an approved batch stays so)
        CheckConstraint(FOUR_EYES, name="four_eyes"),
        # 9c-2b-2: the answers never exceed the lines; a COMPLETED batch has an answer for every line
        CheckConstraint(SETTLED_SHAPE, name="settled_shape"),
        # RULE + PERF: one draft per outlet (a second draft waits on this index, then 409s)
        Index(
            "uq_rider_payout_batches_outlet_draft",
            "outlet_id",
            unique=True,
            postgresql_where=text("status = 'DRAFT'"),
        ),
        Index("ix_rider_payout_batches_outlet", "outlet_id", "created_at"),
        Index("ix_rider_payout_batches_expiry", "expires_at", postgresql_where=text("status = 'DRAFT'")),
    )

    def close(self, status: PayoutBatchStatus, decided_by: uuid.UUID | None, note: str | None = None) -> None:
        """
        DRAFT -> APPROVED / CANCELLED (a person) or EXPIRED (the expiry job: nobody), once. The caller holds the row
        lock and checked four eyes; the lines and the ledger are the caller's (payouts.py), in the same transaction.
        """
        if self.status != PayoutBatchStatus.DRAFT or status is PayoutBatchStatus.DRAFT:
            raise ValueError(f"a payout batch is decided once: {self.status} -> {status}")
        if (decided_by is None) != (status is PayoutBatchStatus.EXPIRED):
            raise ValueError("APPROVED / CANCELLED name who decided; EXPIRED names nobody")
        self.status = status.value
        self.decided_by = decided_by
        self.decided_at = func.now()  # the DB clock
        if note is not None:
            self.note = note

    def complete(self) -> None:
        """APPROVED -> COMPLETED: the bank answered for every line (the caller holds the row lock and counted)."""
        if self.status != PayoutBatchStatus.APPROVED:
            raise ValueError(f"only an approved payout batch completes: {self.status}")
        self.status = PayoutBatchStatus.COMPLETED.value
        self.completed_at = func.now()  # the DB clock


class RiderPayoutLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    One rider's payout in a batch: the whole balance at the draft, and a SNAPSHOT of the account it goes to (IFSC,
    last 4, holder, when that account last changed; 9c-2b-2: the bank's beneficiary reference), so a later account
    change never redirects an approved line. 9c-2b-2: APPROVED -> SENDING (a sender claimed it: sent_at, attempts)
    -> PAID (bank_ref) | FAILED (failure_code; a PAYOUT_REVERSAL gave the money back). The transfer's idempotency
    key at the bank is the line's id, on every attempt.
    """

    __tablename__ = "rider_payout_lines"

    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("rider_payout_batches.id"), nullable=False)
    rider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("riders.id"), nullable=False)
    rider_admin_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)  # copied: "never approve your own pay"
    amount_paise: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=PayoutLineStatus.HELD)
    ifsc: Mapped[str] = mapped_column(String(11), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    holder_name: Mapped[str] = mapped_column(String(HOLDER_NAME_MAX), nullable=False)
    account_changed_at: Mapped[datetime] = mapped_column(nullable=False)
    # 9c-2b-2: the bank
    beneficiary_ref: Mapped[str | None] = mapped_column(String(BANK_REF_MAX), default=None)  # the snapshot
    attempts: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    sent_at: Mapped[datetime | None] = mapped_column(default=None)  # the latest claim
    bank_ref: Mapped[str | None] = mapped_column(String(BANK_REF_MAX), default=None)  # the bank's transfer
    failure_code: Mapped[str | None] = mapped_column(String(BANK_FAILURE_CODE_MAX), default=None)
    settled_at: Mapped[datetime | None] = mapped_column(default=None)  # PAID / FAILED: when the answer landed

    __table_args__ = (
        CheckConstraint(_LSTATUS, name="status"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint(LINE_SENT_SHAPE, name="sent_shape"),
        CheckConstraint(LINE_PAID_SHAPE, name="paid_shape"),
        CheckConstraint(LINE_FAILED_SHAPE, name="failed_shape"),
        # PERF: the sender's queue (lines the bank has not answered for)
        Index(
            "ix_rider_payout_lines_open",
            "status",
            "sent_at",
            postgresql_where=text("status IN ('APPROVED', 'SENDING')"),
        ),
        UniqueConstraint("batch_id", "rider_id", name="uq_rider_payout_lines_batch_rider"),
        # PERF: a rider's own payouts, newest first
        Index("ix_rider_payout_lines_rider", "rider_id", "created_at"),
    )


# ================================================================================ 9c-2b-2: the SIMULATED bank
class MockBankBeneficiary(Base):
    """
    The SIMULATED bank's own state ("their database"; only delivery.bank.MockBank and the dev router touch it): a
    registered beneficiary. It keeps the IFSC and the last 4 digits ONLY: not even the simulated bank stores a full
    account number (and a hash of a 9-18 digit number is not a secret: it would be the number).
    """

    __tablename__ = "mock_bank_beneficiaries"

    ref: Mapped[str] = mapped_column(String(BANK_REF_MAX), primary_key=True)
    ifsc: Mapped[str] = mapped_column(String(11), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)


class MockBankTransfer(Base):
    """The SIMULATED bank's transfers: idempotent on the key (a retry with the same key is the same transfer)."""

    __tablename__ = "mock_bank_transfers"

    ref: Mapped[str] = mapped_column(String(BANK_REF_MAX), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    beneficiary_ref: Mapped[str] = mapped_column(ForeignKey("mock_bank_beneficiaries.ref"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(BANK_FAILURE_CODE_MAX), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(server_default=text("now()"), nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('FAILED', 'PENDING', 'PROCESSED')", name="status"),
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        Index("uq_mock_bank_transfers_key", "idempotency_key", unique=True),
    )


class MockBankControl(Base):
    """
    One row: the simulated bank's switches, for demos and chaos tests: `down` (every call fails: an outage),
    `latency_ms` (slow), `reject_accounts` (registrations refused), `fail_transfers` (transfers refused), `hold_pending`
    (transfers stay PENDING until settled through the dev router) and `lose_answers` (the transfer is made, then the
    answer is lost: the caller sees a timeout, the case that must never pay twice).
    """

    __tablename__ = "mock_bank_control"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    down: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reject_accounts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    fail_transfers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    hold_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    lose_answers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (CheckConstraint("id = 1", name="single_row"), CheckConstraint("latency_ms >= 0", name="latency"))
