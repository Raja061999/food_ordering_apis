"""rider payouts, part 2: the payout bank (sending lines, the bank's answers, the simulated bank) (9c-2b-2)

PURPOSE:    Phase 9c-2b-2 (ADR 0046):
            - rider_payout_accounts: + beneficiary_ref (the bank's reference: the full number is handed to the bank
              once and never stored), + failed_at / failure_code (a transfer to it was refused) + CHECK failure_shape;
            - rider_payout_batches: + COMPLETED (CHECK status swap), + paid_count / paid_paise / failed_count /
              failed_paise / completed_at; decided_shape and four_eyes now cover COMPLETED; + CHECK settled_shape;
            - rider_payout_lines: + SENDING / PAID / FAILED (CHECK status swap), + beneficiary_ref (the snapshot),
              attempts, sent_at, bank_ref, failure_code, settled_at and their shape CHECKs; CONCURRENTLY, outside the
              transaction: ix_rider_payout_lines_open (the sender's queue);
            - mock_bank_beneficiaries / mock_bank_transfers / mock_bank_control (new): the SIMULATED bank's own state
              (payments are simulated only: no real bank). Not even it keeps a full account number.
            Every new CHECK on an existing table is added NOT VALID, then VALIDATEd; every new column is NULL or has a
            constant default (metadata-only).
LAYER:      migrations
Revision:   0048  (down: 0047)
Created:    2026-11-26

DOWNGRADE: refuses (the CHECK swaps fail) while a COMPLETED batch or a SENDING / PAID / FAILED line exists; otherwise
drops the index, the simulated bank's tables, the checks and the columns. Beneficiary references are lost (the
accounts would have to be entered again).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract). Here
    every NOT NULL column is added WITH a constant default (PostgreSQL >= 11: metadata-only, no rewrite)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0048"
down_revision: str | Sequence[str] | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_BATCH_STATUSES = ("APPROVED", "CANCELLED", "DRAFT", "EXPIRED")
BATCH_STATUSES = ("APPROVED", "CANCELLED", "COMPLETED", "DRAFT", "EXPIRED")
OLD_LINE_STATUSES = ("APPROVED", "HELD", "REVERSED")
LINE_STATUSES = ("APPROVED", "FAILED", "HELD", "PAID", "REVERSED", "SENDING")

OLD_DECIDED = (
    "(status = 'DRAFT') = (decided_at IS NULL) AND (status IN ('APPROVED', 'CANCELLED')) = (decided_by IS NOT NULL)"
)
DECIDED = (
    "(status = 'DRAFT') = (decided_at IS NULL)"
    " AND (status IN ('APPROVED', 'CANCELLED', 'COMPLETED')) = (decided_by IS NOT NULL)"
)
OLD_FOUR_EYES = "status <> 'APPROVED' OR decided_by <> created_by"
FOUR_EYES = "status NOT IN ('APPROVED', 'COMPLETED') OR decided_by <> created_by"
SETTLED = (
    "paid_count >= 0 AND failed_count >= 0 AND paid_paise >= 0 AND failed_paise >= 0"
    " AND paid_count + failed_count <= line_count AND paid_paise + failed_paise <= total_paise"
    " AND (status = 'COMPLETED') = (completed_at IS NOT NULL)"
    " AND (status <> 'COMPLETED' OR (paid_count + failed_count = line_count AND paid_paise + failed_paise ="
    " total_paise))"
)
LINE_CHECKS = {
    "ck_rider_payout_lines_attempts_non_negative": "attempts >= 0",
    "ck_rider_payout_lines_sent_shape": (
        "status NOT IN ('SENDING', 'PAID') OR (beneficiary_ref IS NOT NULL AND sent_at IS NOT NULL)"
    ),
    "ck_rider_payout_lines_paid_shape": (
        "(status IN ('FAILED', 'PAID')) = (settled_at IS NOT NULL) AND (status <> 'PAID' OR bank_ref IS NOT NULL)"
    ),
    "ck_rider_payout_lines_failed_shape": "(status = 'FAILED') = (failure_code IS NOT NULL)",
}
ACCOUNT_FAILURE = "(failed_at IS NULL) = (failure_code IS NULL)"


def _check(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _swap(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    _check(table, name, expr)


def _statuses(values: Sequence[str]) -> str:
    return "status IN ('" + "', '".join(sorted(values)) + "')"


def _zero(name: str, big: bool = False) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.BigInteger() if big else sa.Integer(), server_default="0", nullable=False)


def upgrade() -> None:
    # ---- accounts: the bank's reference, a refused transfer
    op.add_column("rider_payout_accounts", sa.Column("beneficiary_ref", sa.String(length=40), nullable=True))
    op.add_column("rider_payout_accounts", sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("rider_payout_accounts", sa.Column("failure_code", sa.String(length=40), nullable=True))
    _check("rider_payout_accounts", "ck_rider_payout_accounts_failure_shape", ACCOUNT_FAILURE)

    # ---- batches: COMPLETED and the bank's answers so far
    for name, big in (("paid_count", False), ("paid_paise", True), ("failed_count", False), ("failed_paise", True)):
        op.add_column("rider_payout_batches", _zero(name, big))
    op.add_column("rider_payout_batches", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
    _swap("rider_payout_batches", "ck_rider_payout_batches_status", _statuses(BATCH_STATUSES))
    _swap("rider_payout_batches", "ck_rider_payout_batches_decided_shape", DECIDED)
    _swap("rider_payout_batches", "ck_rider_payout_batches_four_eyes", FOUR_EYES)
    _check("rider_payout_batches", "ck_rider_payout_batches_settled_shape", SETTLED)

    # ---- lines: sending, paid, failed
    op.add_column("rider_payout_lines", sa.Column("beneficiary_ref", sa.String(length=40), nullable=True))
    op.add_column("rider_payout_lines", _zero("attempts"))
    for name in ("sent_at", "settled_at"):
        op.add_column("rider_payout_lines", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column("rider_payout_lines", sa.Column("bank_ref", sa.String(length=40), nullable=True))
    op.add_column("rider_payout_lines", sa.Column("failure_code", sa.String(length=40), nullable=True))
    _swap("rider_payout_lines", "ck_rider_payout_lines_status", _statuses(LINE_STATUSES))
    for name, expr in LINE_CHECKS.items():
        _check("rider_payout_lines", name, expr)

    # ---- the SIMULATED bank's own state (new tables)
    op.create_table(
        "mock_bank_beneficiaries",
        sa.Column("ref", sa.String(length=40), nullable=False),
        sa.Column("ifsc", sa.String(length=11), nullable=False),
        sa.Column("last4", sa.String(length=4), nullable=False),
        sa.Column("closed", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("ref", name=op.f("pk_mock_bank_beneficiaries")),
    )
    op.create_table(
        "mock_bank_transfers",
        sa.Column("ref", sa.String(length=40), nullable=False),
        sa.Column("idempotency_key", sa.String(length=80), nullable=False),
        sa.Column("beneficiary_ref", sa.String(length=40), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("failure_code", sa.String(length=40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('FAILED', 'PENDING', 'PROCESSED')", name=op.f("ck_mock_bank_transfers_status")),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_mock_bank_transfers_amount_positive")),
        sa.ForeignKeyConstraint(
            ["beneficiary_ref"],
            ["mock_bank_beneficiaries.ref"],
            name=op.f("fk_mock_bank_transfers_beneficiary_ref_mock_bank_beneficiaries"),
        ),
        sa.PrimaryKeyConstraint("ref", name=op.f("pk_mock_bank_transfers")),
    )
    op.create_index("uq_mock_bank_transfers_key", "mock_bank_transfers", ["idempotency_key"], unique=True)
    op.create_table(
        "mock_bank_control",
        sa.Column("id", sa.SmallInteger(), nullable=False),
        sa.Column("down", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("reject_accounts", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("fail_transfers", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("hold_pending", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("lose_answers", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_mock_bank_control_single_row")),
        sa.CheckConstraint("latency_ms >= 0", name=op.f("ck_mock_bank_control_latency")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mock_bank_control")),
    )

    # ---- an index on an existing table: CONCURRENTLY (commits on its own)
    create_index_concurrently(
        "ix_rider_payout_lines_open",
        "rider_payout_lines",
        ["status", "sent_at"],
        where="status IN ('APPROVED', 'SENDING')",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_rider_payout_lines_open")  # commits on its own, before the rest
    op.drop_table("mock_bank_control")
    op.drop_index("uq_mock_bank_transfers_key", table_name="mock_bank_transfers")
    op.drop_table("mock_bank_transfers")
    op.drop_table("mock_bank_beneficiaries")

    for name in LINE_CHECKS:
        op.execute(f"ALTER TABLE rider_payout_lines DROP CONSTRAINT {name}")
    # fails while a SENDING / PAID / FAILED line exists
    _swap("rider_payout_lines", "ck_rider_payout_lines_status", _statuses(OLD_LINE_STATUSES))
    for name in ("failure_code", "bank_ref", "settled_at", "sent_at", "attempts", "beneficiary_ref"):
        op.drop_column("rider_payout_lines", name)

    op.execute("ALTER TABLE rider_payout_batches DROP CONSTRAINT ck_rider_payout_batches_settled_shape")
    _swap("rider_payout_batches", "ck_rider_payout_batches_four_eyes", OLD_FOUR_EYES)
    _swap("rider_payout_batches", "ck_rider_payout_batches_decided_shape", OLD_DECIDED)
    # fails while a COMPLETED batch exists
    _swap("rider_payout_batches", "ck_rider_payout_batches_status", _statuses(OLD_BATCH_STATUSES))
    for name in ("completed_at", "failed_paise", "failed_count", "paid_paise", "paid_count"):
        op.drop_column("rider_payout_batches", name)

    op.execute("ALTER TABLE rider_payout_accounts DROP CONSTRAINT ck_rider_payout_accounts_failure_shape")
    for name in ("failure_code", "failed_at", "beneficiary_ref"):
        op.drop_column("rider_payout_accounts", name)
