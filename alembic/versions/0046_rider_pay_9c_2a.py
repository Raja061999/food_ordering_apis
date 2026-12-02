"""rider pay: rate cards, the earnings ledger, variance resolutions, maker-checker adjustments (9c-2a)

PURPOSE:    Phase 9c-2a (ADR 0044):
            - riders: earnings_balance_paise, earned_period_paise, deducted_period_paise (NOT NULL DEFAULT 0:
              metadata-only) + CHECKs (>= 0; a period never deducts more than it earned) NOT VALID, then VALIDATE;
            - deliveries: + straight_m, attempt_m, attempt_proven (nullable, no default: metadata-only), the pay facts
              the finishing UPDATE measures once; CHECKs NOT VALID, then VALIDATE;
            - rider_rate_cards (new): an outlet's pay terms from effective_from; APPEND-ONLY (trigger);
            - rider_adjustments (new): maker-checker corrections of cash in hand / earnings; CHECK four_eyes and
              not_the_rider (the decider is neither the requester nor the rider); expires_at (EXPIRED undecided);
            - rider_earnings_ledger (new): EARNING / DEDUCTION / ADJUSTMENT rows; APPEND-ONLY (trigger: no UPDATE, no
              DELETE; TRUNCATE only by the table owner); UNIQUE (delivery_id, kind): a delivery is paid once;
            - rider_earnings_pending (new, mutable): finished deliveries with no rate card in force yet;
            - rider_cash_ledger: + resolution, adjustment_id (FK, NOT VALID + VALIDATE: the new column is all NULL),
              the kinds RESOLUTION / ADJUSTMENT (CHECK swap NOT VALID + VALIDATE) and their shape CHECKs, and a
              BEFORE INSERT trigger on RESOLUTION rows: it names a VARIANCE of the same rider, is written by neither
              that variance's cashier nor the rider (four eyes in the DB), never on a reversed variance, CONFIRM
              only for an overage (once), DEDUCT / WAIVE only for a shortfall and never past it. The trigger locks
              the variance row (FOR NO KEY UPDATE), so two concurrent resolutions of one variance serialise even
              without the application's rider lock;
            - idempotency_keys: the scope 'rider_pay' (CHECK swap NOT VALID + VALIDATE);
            - permissions rider_pay:read / manage / adjust_request / adjust_approve / adjust_approve_large and
              rider_cash:review, granted to the SYSTEM roles as default_roles says (ON CONFLICT DO NOTHING);
            - CONCURRENTLY, outside the transaction: ix_rider_cash_ledger_variances, uq_rider_cash_ledger_adjustment.
LAYER:      migrations
Revision:   0046  (down: 0045)
Created:    2026-11-23

DOWNGRADE: refuses (the CHECK swap fails) while RESOLUTION / ADJUSTMENT cash rows or 'rider_pay' idempotency keys
exist; otherwise drops the new indexes, permissions, columns, checks, triggers and tables.

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0046"
down_revision: str | Sequence[str] | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {
    "rider_pay:read": ("ADMIN", "OUTLET_MANAGER", "DELIVERY_MANAGER", "ACCOUNTANT"),
    "rider_pay:manage": ("ADMIN", "OUTLET_MANAGER"),
    "rider_pay:adjust_request": ("ADMIN", "OUTLET_MANAGER", "DELIVERY_MANAGER"),
    "rider_pay:adjust_approve": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
    "rider_pay:adjust_approve_large": ("ADMIN", "ACCOUNTANT"),
    "rider_cash:review": ("ADMIN", "OUTLET_MANAGER", "ACCOUNTANT"),
}
DESCRIPTIONS = {
    "rider_pay:read": "View riders' earnings, rate cards, the variance review queue and pending adjustments",
    "rider_pay:manage": "Publish an outlet's rider rate card (a new card from a future instant; cards are "
    "never edited)",
    "rider_pay:adjust_request": "Request a correction of a rider's cash in hand or earnings (another person approves)",
    "rider_pay:adjust_approve": "Approve or reject a rider adjustment someone else requested (never your own)",
    "rider_pay:adjust_approve_large": "Approve a rider adjustment above the large-amount threshold (with "
    "rider_pay:adjust_approve; never your own)",
    "rider_cash:review": "Resolve a rider's deposit variance: deduct from earnings, waive, or confirm an overage "
    "(never one you counted)",
}
OLD_KINDS = ("COLLECTION", "DEPOSIT", "REVERSAL", "VARIANCE")
KINDS = ("ADJUSTMENT", "COLLECTION", "DEPOSIT", "RESOLUTION", "REVERSAL", "VARIANCE")
OLD_SCOPES = ("checkout", "order", "rider_cash", "wallet")
SCOPES = ("checkout", "order", "rider_cash", "rider_pay", "wallet")

RIDER_CHECKS = {
    "ck_riders_earnings_non_negative": "earnings_balance_paise >= 0",
    "ck_riders_earned_period_non_negative": "earned_period_paise >= 0",
    "ck_riders_deducted_within_earned": "deducted_period_paise BETWEEN 0 AND earned_period_paise",
}
DELIVERY_CHECKS = {
    "ck_deliveries_straight_non_negative": "straight_m IS NULL OR straight_m >= 0",
    "ck_deliveries_attempt_non_negative": "attempt_m IS NULL OR attempt_m >= 0",
    "ck_deliveries_attempt_only_failed": (
        "(attempt_proven IS NULL OR status = 'FAILED') AND (attempt_m IS NULL OR attempt_proven IS NOT NULL)"
    ),
}
CASH_CHECKS = {
    "ck_rider_cash_ledger_resolution": "resolution IS NULL OR resolution IN ('CONFIRM', 'DEDUCT', 'WAIVE')",
    "ck_rider_cash_ledger_resolution_shape": "(kind = 'RESOLUTION') = (resolution IS NOT NULL)",
    "ck_rider_cash_ledger_resolution_amount": (
        "kind <> 'RESOLUTION' OR (amount_paise = 0 AND related_id IS NOT NULL"
        " AND (resolution = 'CONFIRM') = (shortfall_paise = 0) AND shortfall_paise <= 0)"
    ),
    "ck_rider_cash_ledger_adjustment_shape": "(kind = 'ADJUSTMENT') = (adjustment_id IS NOT NULL)",
    "ck_rider_cash_ledger_adjustment_amount": "kind <> 'ADJUSTMENT' OR (amount_paise <> 0 AND shortfall_paise = 0)",
}

APPEND_ONLY = """
CREATE FUNCTION rider_pay_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% rows are append-only (% refused)', TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END $$
"""
NO_TRUNCATE = """
CREATE FUNCTION rider_pay_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT pg_has_role(current_user, (SELECT relowner FROM pg_class WHERE oid = TG_RELID), 'USAGE') THEN
        RAISE EXCEPTION '% cannot be truncated', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NULL;
END $$
"""
RESOLUTION_CHECK = """
CREATE FUNCTION rider_cash_resolution_check() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v rider_cash_ledger%ROWTYPE;
    rider_user uuid;
    resolved bigint;
    decided integer;
BEGIN
    -- the variance row, locked: concurrent resolutions of one variance serialise here (NO KEY UPDATE does not
    -- block the foreign-key KEY SHARE locks other rows take on it)
    SELECT * INTO v FROM rider_cash_ledger WHERE id = NEW.related_id FOR NO KEY UPDATE;
    IF v.id IS NULL OR v.kind <> 'VARIANCE' OR v.rider_id <> NEW.rider_id THEN
        RAISE EXCEPTION 'a resolution names a variance of the same rider' USING ERRCODE = 'check_violation';
    END IF;
    SELECT admin_user_id INTO rider_user FROM riders WHERE id = NEW.rider_id;
    IF NEW.actor_id = v.actor_id OR NEW.actor_id = rider_user THEN
        RAISE EXCEPTION 'four eyes: neither the cashier who counted a variance nor its rider resolves it'
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM rider_cash_ledger x WHERE x.reverses_id = v.id) THEN
        RAISE EXCEPTION 'a reversed variance cannot be resolved' USING ERRCODE = 'check_violation';
    END IF;
    IF (v.amount_paise > 0) <> (NEW.resolution = 'CONFIRM') THEN
        RAISE EXCEPTION 'CONFIRM closes an overage; DEDUCT / WAIVE resolve a shortfall'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(sum(shortfall_paise), 0), count(*) INTO resolved, decided
    FROM rider_cash_ledger WHERE related_id = v.id AND kind = 'RESOLUTION';
    IF v.amount_paise > 0 AND decided > 0 THEN
        RAISE EXCEPTION 'this overage was already confirmed' USING ERRCODE = 'check_violation';
    END IF;
    IF v.shortfall_paise + resolved + NEW.shortfall_paise < 0 THEN
        RAISE EXCEPTION 'a resolution never goes past its variance''s shortfall' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$
"""


def _swap_check(table: str, name: str, column: str, values: Sequence[str]) -> None:
    listed = "', '".join(sorted(values))
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({column} IN ('{listed}')) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _add_checks(table: str, checks: dict[str, str]) -> None:
    for name, expr in checks.items():
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _guard(table: str) -> None:
    op.execute(
        f"CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION rider_pay_append_only()"
    )
    op.execute(
        f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION rider_pay_no_truncate()"
    )


def upgrade() -> None:
    # ---- riders: the stored earnings balance and the pay period's totals
    for column in ("earnings_balance_paise", "earned_period_paise", "deducted_period_paise"):
        op.add_column("riders", sa.Column(column, sa.Integer(), server_default="0", nullable=False))
    _add_checks("riders", RIDER_CHECKS)
    # ---- deliveries: the pay facts (measured once by the finishing UPDATE; NULL on rows finished before 9c-2a)
    op.add_column("deliveries", sa.Column("straight_m", sa.Integer(), nullable=True))
    op.add_column("deliveries", sa.Column("attempt_m", sa.Integer(), nullable=True))
    op.add_column("deliveries", sa.Column("attempt_proven", sa.Boolean(), nullable=True))
    _add_checks("deliveries", DELIVERY_CHECKS)
    op.execute(APPEND_ONLY)
    op.execute(NO_TRUNCATE)

    # ---- rate cards
    op.create_table(
        "rider_rate_cards",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("base_paise", sa.Integer(), nullable=False),
        sa.Column("per_km_paise", sa.Integer(), nullable=False),
        sa.Column("included_m", sa.Integer(), nullable=False),
        sa.Column("failed_attempt_paise", sa.Integer(), nullable=False),
        sa.Column("road_factor_bp", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("base_paise BETWEEN 0 AND 100000", name=op.f("ck_rider_rate_cards_base_range")),
        sa.CheckConstraint(
            "failed_attempt_paise BETWEEN 0 AND 100000", name=op.f("ck_rider_rate_cards_failed_attempt_range")
        ),
        sa.CheckConstraint("included_m BETWEEN 0 AND 50000", name=op.f("ck_rider_rate_cards_included_range")),
        sa.CheckConstraint("per_km_paise BETWEEN 0 AND 10000", name=op.f("ck_rider_rate_cards_per_km_range")),
        sa.CheckConstraint(
            "road_factor_bp BETWEEN 10000 AND 30000", name=op.f("ck_rider_rate_cards_road_factor_range")
        ),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_rider_rate_cards_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_rate_cards")),
    )
    op.create_index("uq_rider_rate_cards_outlet_from", "rider_rate_cards", ["outlet_id", "effective_from"], unique=True)
    _guard("rider_rate_cards")

    # ---- adjustments (maker-checker)
    op.create_table(
        "rider_adjustments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("rider_admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("target", sa.String(length=8), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("related_entry_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("amount_paise <> 0", name=op.f("ck_rider_adjustments_amount_nonzero")),
        sa.CheckConstraint(
            "(status IN ('APPROVED', 'REJECTED')) = (decided_by IS NOT NULL)"
            " AND (status = 'REQUESTED') = (decided_at IS NULL)",
            name=op.f("ck_rider_adjustments_decided_shape"),
        ),
        sa.CheckConstraint(
            "decided_by IS NULL OR decided_by <> requested_by", name=op.f("ck_rider_adjustments_four_eyes")
        ),
        sa.CheckConstraint(
            "requested_by <> rider_admin_user_id AND (decided_by IS NULL OR decided_by <> rider_admin_user_id)",
            name=op.f("ck_rider_adjustments_not_the_rider"),
        ),
        sa.CheckConstraint(
            "status IN ('APPROVED', 'EXPIRED', 'REJECTED', 'REQUESTED')", name=op.f("ck_rider_adjustments_status")
        ),
        sa.CheckConstraint("target IN ('CASH', 'EARNINGS')", name=op.f("ck_rider_adjustments_target")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_rider_adjustments_outlet_id_outlets")),
        sa.ForeignKeyConstraint(
            ["related_entry_id"],
            ["rider_cash_ledger.id"],
            name=op.f("fk_rider_adjustments_related_entry_id_rider_cash_ledger"),
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_adjustments_rider_id_riders")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_adjustments")),
    )
    op.create_index(
        "ix_rider_adjustments_pending",
        "rider_adjustments",
        ["outlet_id", "created_at"],
        postgresql_where=sa.text("status = 'REQUESTED'"),
    )
    op.create_index(
        "ix_rider_adjustments_related_entry",
        "rider_adjustments",
        ["related_entry_id"],
        postgresql_where=sa.text("related_entry_id IS NOT NULL"),
    )
    op.create_index("ix_rider_adjustments_rider", "rider_adjustments", ["rider_id", "created_at"])
    op.create_index(
        "ix_rider_adjustments_expiry",
        "rider_adjustments",
        ["expires_at"],
        postgresql_where=sa.text("status = 'REQUESTED'"),
    )

    # ---- the cash ledger: resolutions and adjustments
    op.add_column("rider_cash_ledger", sa.Column("resolution", sa.String(length=8), nullable=True))
    op.add_column("rider_cash_ledger", sa.Column("adjustment_id", sa.Uuid(), nullable=True))
    op.execute(
        "ALTER TABLE rider_cash_ledger ADD CONSTRAINT fk_rider_cash_ledger_adjustment_id_rider_adjustments"
        " FOREIGN KEY (adjustment_id) REFERENCES rider_adjustments (id) NOT VALID"
    )
    op.execute("ALTER TABLE rider_cash_ledger VALIDATE CONSTRAINT fk_rider_cash_ledger_adjustment_id_rider_adjustments")
    _swap_check("rider_cash_ledger", "ck_rider_cash_ledger_kind", "kind", KINDS)
    _add_checks("rider_cash_ledger", CASH_CHECKS)
    op.execute(RESOLUTION_CHECK)
    op.execute(
        "CREATE TRIGGER rider_cash_resolution_check BEFORE INSERT ON rider_cash_ledger "
        "FOR EACH ROW WHEN (NEW.kind = 'RESOLUTION') EXECUTE FUNCTION rider_cash_resolution_check()"
    )

    # ---- the earnings ledger
    op.create_table(
        "rider_earnings_ledger",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("delivery_id", sa.Uuid(), nullable=True),
        sa.Column("rate_card_id", sa.Uuid(), nullable=True),
        sa.Column("straight_m", sa.Integer(), nullable=True),
        sa.Column("breakdown", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("cash_entry_id", sa.Uuid(), nullable=True),
        sa.Column("adjustment_id", sa.Uuid(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "kind = 'EARNING' OR actor_id IS NOT NULL", name=op.f("ck_rider_earnings_ledger_actor_unless_earning")
        ),
        sa.CheckConstraint(
            "kind <> 'ADJUSTMENT' OR amount_paise <> 0", name=op.f("ck_rider_earnings_ledger_adjustment_amount")
        ),
        sa.CheckConstraint(
            "(kind = 'ADJUSTMENT') = (adjustment_id IS NOT NULL)",
            name=op.f("ck_rider_earnings_ledger_adjustment_shape"),
        ),
        sa.CheckConstraint(
            "kind <> 'DEDUCTION' OR amount_paise < 0", name=op.f("ck_rider_earnings_ledger_deduction_amount")
        ),
        sa.CheckConstraint(
            "(kind = 'DEDUCTION') = (cash_entry_id IS NOT NULL)", name=op.f("ck_rider_earnings_ledger_deduction_shape")
        ),
        sa.CheckConstraint(
            "kind <> 'EARNING' OR (amount_paise >= 0 AND breakdown IS NOT NULL AND straight_m IS NOT NULL"
            " AND rate_card_id IS NOT NULL)",
            name=op.f("ck_rider_earnings_ledger_earning_amount"),
        ),
        sa.CheckConstraint(
            "(kind = 'EARNING') = (delivery_id IS NOT NULL)", name=op.f("ck_rider_earnings_ledger_earning_shape")
        ),
        sa.CheckConstraint(
            "kind IN ('ADJUSTMENT', 'DEDUCTION', 'EARNING')", name=op.f("ck_rider_earnings_ledger_kind")
        ),
        sa.CheckConstraint(
            "straight_m IS NULL OR straight_m BETWEEN 0 AND 200000",
            name=op.f("ck_rider_earnings_ledger_straight_range"),
        ),
        sa.ForeignKeyConstraint(
            ["adjustment_id"],
            ["rider_adjustments.id"],
            name=op.f("fk_rider_earnings_ledger_adjustment_id_rider_adjustments"),
        ),
        sa.ForeignKeyConstraint(
            ["cash_entry_id"],
            ["rider_cash_ledger.id"],
            name=op.f("fk_rider_earnings_ledger_cash_entry_id_rider_cash_ledger"),
        ),
        sa.ForeignKeyConstraint(
            ["delivery_id"], ["deliveries.id"], name=op.f("fk_rider_earnings_ledger_delivery_id_deliveries")
        ),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_rider_earnings_ledger_outlet_id_outlets")),
        sa.ForeignKeyConstraint(
            ["rate_card_id"],
            ["rider_rate_cards.id"],
            name=op.f("fk_rider_earnings_ledger_rate_card_id_rider_rate_cards"),
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_earnings_ledger_rider_id_riders")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_earnings_ledger")),
        # a delivery is paid once (delivery_id is set only on EARNING rows: CHECK earning_shape)
        sa.UniqueConstraint("delivery_id", "kind", name="uq_rider_earnings_ledger_delivery_kind"),
    )
    earnings_indexes: list[tuple[str, list[str], bool, str | None]] = [
        ("ix_rider_earnings_ledger_outlet", ["outlet_id", "created_at"], False, None),
        ("ix_rider_earnings_ledger_rate_card", ["rate_card_id"], False, "rate_card_id IS NOT NULL"),
        ("ix_rider_earnings_ledger_rider", ["rider_id", "created_at"], False, None),
        ("uq_rider_earnings_ledger_adjustment", ["adjustment_id"], True, "adjustment_id IS NOT NULL"),
        ("uq_rider_earnings_ledger_cash_entry", ["cash_entry_id"], True, "cash_entry_id IS NOT NULL"),
    ]
    for name, columns, unique, where in earnings_indexes:
        op.create_index(
            name,
            "rider_earnings_ledger",
            columns,
            unique=unique,
            postgresql_where=sa.text(where) if where else None,
        )
    _guard("rider_earnings_ledger")

    # ---- deliveries waiting for a rate card (mutable: deleted when priced)
    op.create_table(
        "rider_earnings_pending",
        sa.Column("delivery_id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("reason IN ('NO_RATE_CARD')", name=op.f("ck_rider_earnings_pending_reason")),
        sa.ForeignKeyConstraint(
            ["delivery_id"], ["deliveries.id"], name=op.f("fk_rider_earnings_pending_delivery_id_deliveries")
        ),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["outlets.id"], name=op.f("fk_rider_earnings_pending_outlet_id_outlets")
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_earnings_pending_rider_id_riders")),
        sa.PrimaryKeyConstraint("delivery_id", name=op.f("pk_rider_earnings_pending")),
    )
    op.create_index("ix_rider_earnings_pending_outlet", "rider_earnings_pending", ["outlet_id", "finished_at"])
    op.create_index("ix_rider_earnings_pending_rider", "rider_earnings_pending", ["rider_id"])

    # ---- staff Idempotency-Keys for adjustments
    _swap_check("idempotency_keys", "ck_idempotency_keys_scope", "scope", SCOPES)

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

    # ---- indexes on an existing (append-only, growing) table: CONCURRENTLY (each commits on its own)
    create_index_concurrently(
        "ix_rider_cash_ledger_variances", "rider_cash_ledger", ["outlet_id", "created_at"], where="kind = 'VARIANCE'"
    )
    create_index_concurrently(
        "uq_rider_cash_ledger_adjustment",
        "rider_cash_ledger",
        ["adjustment_id"],
        unique=True,
        where="adjustment_id IS NOT NULL",
    )


def downgrade() -> None:
    for name in ("uq_rider_cash_ledger_adjustment", "ix_rider_cash_ledger_variances"):
        drop_index_concurrently(name)  # each commits on its own, before the rest
    for code in GRANTS:
        for table, column in (
            ("user_permission_overrides", "permission_code"),
            ("role_permissions", "permission_code"),
        ):
            op.execute(sa.text(f"DELETE FROM {table} WHERE {column} = :c").bindparams(c=code))  # noqa: S608 - constants
        op.execute(sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=code))

    _swap_check("idempotency_keys", "ck_idempotency_keys_scope", "scope", OLD_SCOPES)  # fails if rider_pay keys exist
    op.drop_table("rider_earnings_pending")
    op.drop_table("rider_earnings_ledger")  # its indexes and triggers go with it
    op.execute("DROP TRIGGER rider_cash_resolution_check ON rider_cash_ledger")
    op.execute("DROP FUNCTION rider_cash_resolution_check()")
    for name in CASH_CHECKS:
        op.execute(f"ALTER TABLE rider_cash_ledger DROP CONSTRAINT {name}")
    _swap_check("rider_cash_ledger", "ck_rider_cash_ledger_kind", "kind", OLD_KINDS)  # fails if 9c-2a rows exist
    op.execute("ALTER TABLE rider_cash_ledger DROP CONSTRAINT fk_rider_cash_ledger_adjustment_id_rider_adjustments")
    op.drop_column("rider_cash_ledger", "adjustment_id")
    op.drop_column("rider_cash_ledger", "resolution")
    op.drop_table("rider_adjustments")
    op.drop_table("rider_rate_cards")
    op.execute("DROP FUNCTION rider_pay_no_truncate()")
    op.execute("DROP FUNCTION rider_pay_append_only()")
    for name in DELIVERY_CHECKS:
        op.execute(f"ALTER TABLE deliveries DROP CONSTRAINT {name}")
    for column in ("attempt_proven", "attempt_m", "straight_m"):
        op.drop_column("deliveries", column)
    for name in RIDER_CHECKS:
        op.execute(f"ALTER TABLE riders DROP CONSTRAINT {name}")
    for column in ("deducted_period_paise", "earned_period_paise", "earnings_balance_paise"):
        op.drop_column("riders", column)
