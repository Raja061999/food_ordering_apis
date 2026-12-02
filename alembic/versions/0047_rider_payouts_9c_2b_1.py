"""rider payouts: payout accounts, payout batches + lines, numbered pay periods on the earnings ledger (9c-2b-1)

PURPOSE:    Phase 9c-2b-1 (ADR 0045):
            - riders: + pay_period (NOT NULL DEFAULT 1: metadata-only) + CHECK >= 1 NOT VALID, then VALIDATE;
            - rider_payout_accounts (new): one per rider: IFSC, holder, LAST 4 digits only (the full number is never
              stored); CHECK not_the_rider (a rider never sets their own); changed_at starts the payout hold;
            - rider_payout_batches (new): DRAFT -> APPROVED | CANCELLED | EXPIRED; CHECK four_eyes (the approver is
              never the drafter); one DRAFT per outlet (partial unique index);
            - rider_payout_lines (new): one per rider per batch (UNIQUE), amount > 0, a snapshot of the account;
            - rider_earnings_ledger:
                - kind widened to varchar(16) (metadata-only) and the kinds PAYOUT / PAYOUT_REVERSAL (CHECK swap NOT
                  VALID + VALIDATE);
                - + payout_line_id (FK NOT VALID + VALIDATE: the new column is all NULL) and its shape / sign CHECKs;
                  actor_unless_earning now also lets the expiry job's PAYOUT_REVERSAL have no actor;
                - + pay_period: ADD with DEFAULT 1 (every existing row is in the first period, which is true: no
                  payout ever ran), then DROP DEFAULT; a BEFORE INSERT trigger stamps every new row from the rider row
                  (rider_earnings_ledger_period), so no write path can put a row in the wrong period;
                - CONCURRENTLY, outside the transaction: uq_rider_earnings_ledger_payout_line (a line takes the money
                  once and gives it back at most once);
            - permissions rider_pay:payout_account / payout_draft / payout_approve / payout_approve_large, granted to
              the SYSTEM roles as default_roles says (ON CONFLICT DO NOTHING).
LAYER:      migrations
Revision:   0047  (down: 0046)
Created:    2026-11-25

DOWNGRADE: refuses (the CHECK swap fails) while PAYOUT / PAYOUT_REVERSAL ledger rows exist; otherwise drops the new
index, permissions, trigger, columns, checks and tables. Riders' pay periods are lost (they only exist with payouts).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract). Here
    both NOT NULL columns are added WITH a constant default (PostgreSQL >= 11: metadata-only, no rewrite, no row
    trigger fires), which is the same thing without the batches
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0047"
down_revision: str | Sequence[str] | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {
    "rider_pay:payout_account": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
    "rider_pay:payout_draft": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
    "rider_pay:payout_approve": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
    "rider_pay:payout_approve_large": ("ADMIN", "ACCOUNTANT"),
}
DESCRIPTIONS = {
    "rider_pay:payout_account": "Set a rider's payout bank account (IFSC, holder, last 4 digits kept; the full number "
    "is never stored); never your own",
    "rider_pay:payout_draft": "Draft or cancel an outlet's rider payout batch (the money is held from the riders' "
    "balances until it is approved or cancelled)",
    "rider_pay:payout_approve": "Approve a rider payout batch someone else drafted (never your own, never one that "
    "pays you)",
    "rider_pay:payout_approve_large": "Approve a rider payout batch above the large-amount threshold (with "
    "rider_pay:payout_approve)",
}
OLD_KINDS = ("ADJUSTMENT", "DEDUCTION", "EARNING")
KINDS = ("ADJUSTMENT", "DEDUCTION", "EARNING", "PAYOUT", "PAYOUT_REVERSAL")
OLD_ACTOR = "kind = 'EARNING' OR actor_id IS NOT NULL"
ACTOR = "kind IN ('EARNING', 'PAYOUT_REVERSAL') OR actor_id IS NOT NULL"
LEDGER_CHECKS = {
    "ck_rider_earnings_ledger_payout_shape": "(kind IN ('PAYOUT', 'PAYOUT_REVERSAL')) = (payout_line_id IS NOT NULL)",
    "ck_rider_earnings_ledger_payout_amount": (
        "(kind <> 'PAYOUT' OR amount_paise < 0) AND (kind <> 'PAYOUT_REVERSAL' OR amount_paise > 0)"
    ),
}
IFSC = "^[A-Z]{4}0[A-Z0-9]{6}$"
LINE_FK = "fk_rider_earnings_ledger_payout_line_id_rider_payout_lines"

PERIOD_STAMP = """
CREATE FUNCTION rider_earnings_ledger_period() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- the rider row is locked by every writer (lock_riders / FOR UPDATE), so its period cannot move meanwhile
    SELECT pay_period INTO NEW.pay_period FROM riders WHERE id = NEW.rider_id;
    RETURN NEW;
END $$
"""


def _check(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _swap(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    _check(table, name, expr)


def _kinds(values: Sequence[str]) -> str:
    return "kind IN ('" + "', '".join(sorted(values)) + "')"


def upgrade() -> None:
    # ---- riders: the pay period's number
    op.add_column("riders", sa.Column("pay_period", sa.Integer(), server_default="1", nullable=False))
    _check("riders", "ck_riders_pay_period_positive", "pay_period >= 1")

    # ---- payout accounts (one per rider; never the full number)
    op.create_table(
        "rider_payout_accounts",
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("rider_admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("holder_name", sa.String(length=100), nullable=False),
        sa.Column("ifsc", sa.String(length=11), nullable=False),
        sa.Column("last4", sa.String(length=4), nullable=False),
        sa.Column("changed_by", sa.Uuid(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint(f"ifsc ~ '{IFSC}'", name=op.f("ck_rider_payout_accounts_ifsc_format")),
        sa.CheckConstraint("last4 ~ '^[0-9]{4}$'", name=op.f("ck_rider_payout_accounts_last4_format")),
        sa.CheckConstraint(
            "char_length(holder_name) BETWEEN 2 AND 100", name=op.f("ck_rider_payout_accounts_holder_name_length")
        ),
        sa.CheckConstraint("changed_by <> rider_admin_user_id", name=op.f("ck_rider_payout_accounts_not_the_rider")),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_payout_accounts_rider_id_riders")),
        sa.PrimaryKeyConstraint("rider_id", name=op.f("pk_rider_payout_accounts")),
    )

    # ---- payout batches (maker-checker) and their lines
    op.create_table(
        "rider_payout_batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("total_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("line_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint(
            "status IN ('APPROVED', 'CANCELLED', 'DRAFT', 'EXPIRED')", name=op.f("ck_rider_payout_batches_status")
        ),
        sa.CheckConstraint(
            "total_paise >= 0 AND line_count >= 0", name=op.f("ck_rider_payout_batches_totals_non_negative")
        ),
        sa.CheckConstraint(
            "(status = 'DRAFT') = (decided_at IS NULL)"
            " AND (status IN ('APPROVED', 'CANCELLED')) = (decided_by IS NOT NULL)",
            name=op.f("ck_rider_payout_batches_decided_shape"),
        ),
        sa.CheckConstraint(
            "status <> 'APPROVED' OR decided_by <> created_by", name=op.f("ck_rider_payout_batches_four_eyes")
        ),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_rider_payout_batches_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_payout_batches")),
    )
    op.create_index(
        "uq_rider_payout_batches_outlet_draft",
        "rider_payout_batches",
        ["outlet_id"],
        unique=True,
        postgresql_where=sa.text("status = 'DRAFT'"),
    )
    op.create_index("ix_rider_payout_batches_outlet", "rider_payout_batches", ["outlet_id", "created_at"])
    op.create_index(
        "ix_rider_payout_batches_expiry",
        "rider_payout_batches",
        ["expires_at"],
        postgresql_where=sa.text("status = 'DRAFT'"),
    )
    op.create_table(
        "rider_payout_lines",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("rider_admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("ifsc", sa.String(length=11), nullable=False),
        sa.Column("last4", sa.String(length=4), nullable=False),
        sa.Column("holder_name", sa.String(length=100), nullable=False),
        sa.Column("account_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_rider_payout_lines_amount_positive")),
        sa.CheckConstraint("status IN ('APPROVED', 'HELD', 'REVERSED')", name=op.f("ck_rider_payout_lines_status")),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["rider_payout_batches.id"], name=op.f("fk_rider_payout_lines_batch_id_rider_payout_batches")
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_payout_lines_rider_id_riders")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_payout_lines")),
        sa.UniqueConstraint("batch_id", "rider_id", name="uq_rider_payout_lines_batch_rider"),
    )
    op.create_index("ix_rider_payout_lines_rider", "rider_payout_lines", ["rider_id", "created_at"])

    # ---- the earnings ledger: payout kinds, the line, the period (stamped by a trigger)
    op.alter_column("rider_earnings_ledger", "kind", type_=sa.String(length=16), existing_nullable=False)
    _swap("rider_earnings_ledger", "ck_rider_earnings_ledger_kind", _kinds(KINDS))
    op.add_column("rider_earnings_ledger", sa.Column("payout_line_id", sa.Uuid(), nullable=True))
    op.execute(
        f"ALTER TABLE rider_earnings_ledger ADD CONSTRAINT {LINE_FK}"
        " FOREIGN KEY (payout_line_id) REFERENCES rider_payout_lines (id) NOT VALID"
    )
    op.execute(f"ALTER TABLE rider_earnings_ledger VALIDATE CONSTRAINT {LINE_FK}")
    _swap("rider_earnings_ledger", "ck_rider_earnings_ledger_actor_unless_earning", ACTOR)
    for name, expr in LEDGER_CHECKS.items():
        _check("rider_earnings_ledger", name, expr)
    op.add_column("rider_earnings_ledger", sa.Column("pay_period", sa.Integer(), server_default="1", nullable=False))
    op.alter_column("rider_earnings_ledger", "pay_period", server_default=None)  # the trigger stamps every new row
    op.execute(PERIOD_STAMP)
    op.execute(
        "CREATE TRIGGER rider_earnings_ledger_period BEFORE INSERT ON rider_earnings_ledger "
        "FOR EACH ROW EXECUTE FUNCTION rider_earnings_ledger_period()"
    )

    # ---- permissions + their default grants (system roles only), idempotent
    for code, roles in GRANTS.items():
        op.execute(
            sa.text(
                "INSERT INTO permissions (code, module, description) VALUES (:code, :module, :d)"
                " ON CONFLICT (code) DO NOTHING"
            ).bindparams(code=code, module=code.split(":", 1)[0], d=DESCRIPTIONS[code])
        )
        op.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_code)"
                " SELECT id, :code FROM roles WHERE is_system AND name = ANY(:roles) ON CONFLICT DO NOTHING"
            ).bindparams(sa.bindparam("roles", type_=sa.ARRAY(sa.String)), code=code, roles=list(roles))
        )

    # ---- an index on an existing (append-only, growing) table: CONCURRENTLY (commits on its own)
    create_index_concurrently(
        "uq_rider_earnings_ledger_payout_line",
        "rider_earnings_ledger",
        ["payout_line_id", "kind"],
        unique=True,
        where="payout_line_id IS NOT NULL",
    )


def downgrade() -> None:
    drop_index_concurrently("uq_rider_earnings_ledger_payout_line")  # commits on its own, before the rest
    for code in GRANTS:
        for table, column in (
            ("user_permission_overrides", "permission_code"),
            ("role_permissions", "permission_code"),
        ):
            op.execute(sa.text(f"DELETE FROM {table} WHERE {column} = :c").bindparams(c=code))  # noqa: S608 - constants
        op.execute(sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=code))

    op.execute("DROP TRIGGER rider_earnings_ledger_period ON rider_earnings_ledger")
    op.execute("DROP FUNCTION rider_earnings_ledger_period()")
    op.drop_column("rider_earnings_ledger", "pay_period")
    _swap("rider_earnings_ledger", "ck_rider_earnings_ledger_kind", _kinds(OLD_KINDS))  # fails if payout rows exist
    for name in LEDGER_CHECKS:
        op.execute(f"ALTER TABLE rider_earnings_ledger DROP CONSTRAINT {name}")
    _swap("rider_earnings_ledger", "ck_rider_earnings_ledger_actor_unless_earning", OLD_ACTOR)
    op.execute(f"ALTER TABLE rider_earnings_ledger DROP CONSTRAINT {LINE_FK}")
    op.drop_column("rider_earnings_ledger", "payout_line_id")
    op.alter_column("rider_earnings_ledger", "kind", type_=sa.String(length=12), existing_nullable=False)

    op.drop_table("rider_payout_lines")
    op.drop_table("rider_payout_batches")
    op.drop_table("rider_payout_accounts")
    op.execute("ALTER TABLE riders DROP CONSTRAINT ck_riders_pay_period_positive")
    op.drop_column("riders", "pay_period")
