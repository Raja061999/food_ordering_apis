"""rider COD cash: the rider cash ledger, stored balances, drawer links, staff idempotency keys (9c-1)

PURPOSE:    Phase 9c-1 (ADR 0043):
            - riders: cash_in_hand_paise, shortfall_open_paise (NOT NULL DEFAULT 0: metadata-only), cash_held_since,
              cash_hold_alerted_at, + CHECKs (>= 0; "held since" exactly while cash is held) added NOT VALID, then
              VALIDATE (a SHARE UPDATE EXCLUSIVE scan: riders keep working);
            - rider_cash_ledger (new): one row per effect on a rider's balances (COLLECTION / DEPOSIT / VARIANCE /
              REVERSAL); APPEND-ONLY by trigger: DELETE refused, an UPDATE refused unless it only flips a
              COLLECTION's settlement (HELD <-> DEPOSITED + settled_by_id) or blanks `note` (erasure), TRUNCATE
              refused to anyone but the table owner (the DML-only app role has no TRUNCATE privilege anyway; tests
              and ops reset as the owner);
            - pos_cash_movements: kind VARCHAR(8) -> (24) (a widening: catalog-only, no rewrite), the new kinds
              (RIDER_CASH_DEPOSIT / RIDER_CASH_REVERSAL / COD_HANDOVER: CHECK swap NOT VALID + VALIDATE), the source
              links rider_cash_entry_id / order_id (FKs NOT VALID + VALIDATE) with link CHECKs;
            - idempotency_keys: customer_id nullable, + admin_user_id (FK, CASCADE) and subject_id, CHECK exactly one
              owner, scope + 'rider_cash';
            - permissions rider_cash:read / deposit / reverse / override and dispatch:override_cash_limit, granted to
              the SYSTEM roles as default_roles says (ON CONFLICT DO NOTHING: a customised role keeps its grants; the
              permission cache is bumped by scripts/seed_rbac.py and, as a backstop, the startup fingerprint);
            - CONCURRENTLY, outside the transaction: ix_riders_holding_cash, ix_riders_cash_aging,
              uq_pos_cash_movements_rider_cash, uq_pos_cash_movements_order,
              uq_idempotency_keys_admin_scope_subject_key.
LAYER:      migrations
Revision:   0045  (down: 0044)
Created:    2026-11-20

DOWNGRADE: refuses (the ALTER fails) while COD drawer movements exist (kind longer than 8); otherwise drops the new
indexes, permissions, columns, checks and the ledger. Staff idempotency keys are deleted first.

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0045"
down_revision: str | Sequence[str] | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {
    "rider_cash:read": ("ADMIN", "OUTLET_MANAGER", "CASHIER", "DELIVERY_MANAGER", "ACCOUNTANT"),
    "rider_cash:deposit": ("ADMIN", "OUTLET_MANAGER", "CASHIER"),
    "rider_cash:reverse": ("ADMIN", "OUTLET_MANAGER"),
    "rider_cash:override": ("ADMIN",),
    "dispatch:override_cash_limit": ("ADMIN", "OUTLET_MANAGER", "DELIVERY_MANAGER"),
}
DESCRIPTIONS = {
    "rider_cash:read": "View riders' cash-on-delivery balances, cash entries and per-shift cash figures",
    "rider_cash:deposit": "Count a rider's cash-on-delivery into your open POS drawer (never your own)",
    "rider_cash:reverse": "Reverse a rider cash deposit while its POS shift is still open (reason required)",
    "rider_cash:override": "Deactivate a staff account whose rider still holds cash or owes a shortfall",
    "dispatch:override_cash_limit": "Assign a cash-on-delivery order to a rider past the cash limit "
    "(reason required, audited)",
}
OLD_CASH_KINDS = ("CASH_IN", "CASH_OUT")
CASH_KINDS = ("CASH_IN", "CASH_OUT", "COD_HANDOVER", "RIDER_CASH_DEPOSIT", "RIDER_CASH_REVERSAL")
OLD_SCOPES = ("checkout", "order", "wallet")
SCOPES = ("checkout", "order", "wallet", "rider_cash")

RIDER_CHECKS = {
    "ck_riders_cash_in_hand_non_negative": "cash_in_hand_paise >= 0",
    "ck_riders_shortfall_non_negative": "shortfall_open_paise >= 0",
    "ck_riders_cash_held_since_matches": "(cash_in_hand_paise > 0) = (cash_held_since IS NOT NULL)",
    "ck_riders_cash_alert_while_held": "cash_hold_alerted_at IS NULL OR cash_held_since IS NOT NULL",
}
MOVEMENT_CHECKS = {
    "ck_pos_cash_movements_rider_cash_link": (
        "(kind IN ('RIDER_CASH_DEPOSIT', 'RIDER_CASH_REVERSAL')) = (rider_cash_entry_id IS NOT NULL)"
    ),
    "ck_pos_cash_movements_cod_handover_link": "(kind = 'COD_HANDOVER') = (order_id IS NOT NULL)",
}

GUARD = """
CREATE FUNCTION rider_cash_ledger_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- (a) a COLLECTION's settlement flip (a SETTLE deposit, or its reversal): nothing else may change
        IF OLD.kind = 'COLLECTION'
           AND (to_jsonb(NEW) - 'settlement_state' - 'settled_by_id')
             = (to_jsonb(OLD) - 'settlement_state' - 'settled_by_id') THEN
            RETURN NEW;
        END IF;
        -- (b) erasure: a free-text note blanked, nothing else changed
        IF NEW.note IS NULL AND (to_jsonb(NEW) - 'note') = (to_jsonb(OLD) - 'note') THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'rider_cash_ledger rows are append-only (% refused)', TG_OP USING ERRCODE = 'restrict_violation';
END $$
"""
NO_TRUNCATE = """
CREATE FUNCTION rider_cash_ledger_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT pg_has_role(current_user, (SELECT relowner FROM pg_class WHERE oid = TG_RELID), 'USAGE') THEN
        RAISE EXCEPTION 'rider_cash_ledger cannot be truncated' USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NULL;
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


def _add_fk(table: str, name: str, column: str, target: str, on_delete: str = "") -> None:
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({column})"
        f" REFERENCES {target} (id){on_delete} NOT VALID"
    )
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    # ---- riders: the stored balances
    op.add_column("riders", sa.Column("cash_in_hand_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("riders", sa.Column("shortfall_open_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("riders", sa.Column("cash_held_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("riders", sa.Column("cash_hold_alerted_at", sa.DateTime(timezone=True), nullable=True))
    _add_checks("riders", RIDER_CHECKS)

    # ---- the ledger
    op.create_table(
        "rider_cash_ledger",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("shortfall_paise", sa.Integer(), server_default="0", nullable=False),
        sa.Column("delivery_id", sa.Uuid(), nullable=True),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("proof", sa.String(length=12), nullable=True),
        sa.Column("settlement_state", sa.String(length=10), nullable=True),
        sa.Column("settled_by_id", sa.Uuid(), nullable=True),
        sa.Column("pos_shift_id", sa.Uuid(), nullable=True),
        sa.Column("related_id", sa.Uuid(), nullable=True),
        sa.Column("reverses_id", sa.Uuid(), nullable=True),
        sa.Column("reason_code", sa.String(length=32), nullable=True),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("needs_review", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(kind = 'COLLECTION') = (delivery_id IS NOT NULL AND order_id IS NOT NULL AND proof IS NOT NULL"
            " AND settlement_state IS NOT NULL)",
            name=op.f("ck_rider_cash_ledger_collection_shape"),
        ),
        sa.CheckConstraint(
            "(kind = 'REVERSAL') = (reverses_id IS NOT NULL)", name=op.f("ck_rider_cash_ledger_reversal_shape")
        ),
        sa.CheckConstraint(
            "(settlement_state = 'DEPOSITED') = (settled_by_id IS NOT NULL)",
            name=op.f("ck_rider_cash_ledger_settled_by_matches"),
        ),
        sa.CheckConstraint(
            "kind <> 'COLLECTION' OR (amount_paise > 0 AND shortfall_paise = 0)",
            name=op.f("ck_rider_cash_ledger_collection_amount"),
        ),
        sa.CheckConstraint(
            "kind <> 'DEPOSIT' OR (amount_paise < 0 AND shortfall_paise = 0 AND pos_shift_id IS NOT NULL)",
            name=op.f("ck_rider_cash_ledger_deposit_amount"),
        ),
        sa.CheckConstraint(
            "kind <> 'VARIANCE' OR (amount_paise <> 0 AND shortfall_paise = greatest(-amount_paise, 0)"
            " AND reason_code IS NOT NULL AND pos_shift_id IS NOT NULL)",
            name=op.f("ck_rider_cash_ledger_variance_amount"),
        ),
        sa.CheckConstraint(
            "kind IN ('COLLECTION', 'DEPOSIT', 'REVERSAL', 'VARIANCE')", name=op.f("ck_rider_cash_ledger_kind")
        ),
        sa.CheckConstraint("proof IS NULL OR proof IN ('CODE', 'DISPATCHER')", name=op.f("ck_rider_cash_ledger_proof")),
        sa.CheckConstraint(
            "reason_code IS NULL OR reason_code IN ('CASH_FOUND', 'CASH_LOST', 'CHANGE_GIVEN', 'CODE_LOCKED',"
            " 'COUNTING_ERROR', 'CUSTOMER_CANNOT_SEE_CODE', 'CUSTOMER_SHORT_PAID', 'OTHER')",
            name=op.f("ck_rider_cash_ledger_reason_code"),
        ),
        sa.CheckConstraint(
            "settlement_state IS NULL OR settlement_state IN ('DEPOSITED', 'HELD')",
            name=op.f("ck_rider_cash_ledger_settlement_state"),
        ),
        sa.ForeignKeyConstraint(
            ["delivery_id"], ["deliveries.id"], name=op.f("fk_rider_cash_ledger_delivery_id_deliveries")
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_rider_cash_ledger_order_id_orders")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_rider_cash_ledger_outlet_id_outlets")),
        sa.ForeignKeyConstraint(
            ["pos_shift_id"], ["pos_shifts.id"], name=op.f("fk_rider_cash_ledger_pos_shift_id_pos_shifts")
        ),
        sa.ForeignKeyConstraint(
            ["related_id"], ["rider_cash_ledger.id"], name=op.f("fk_rider_cash_ledger_related_id_rider_cash_ledger")
        ),
        sa.ForeignKeyConstraint(
            ["reverses_id"], ["rider_cash_ledger.id"], name=op.f("fk_rider_cash_ledger_reverses_id_rider_cash_ledger")
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_cash_ledger_rider_id_riders")),
        sa.ForeignKeyConstraint(
            ["settled_by_id"],
            ["rider_cash_ledger.id"],
            name=op.f("fk_rider_cash_ledger_settled_by_id_rider_cash_ledger"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rider_cash_ledger")),
    )
    ledger_indexes: list[tuple[str, list[str], bool, str | None]] = [
        ("ix_rider_cash_ledger_held", ["rider_id"], False, "settlement_state = 'HELD'"),
        ("ix_rider_cash_ledger_order", ["order_id"], False, "order_id IS NOT NULL"),
        ("ix_rider_cash_ledger_outlet", ["outlet_id", "created_at"], False, None),
        ("ix_rider_cash_ledger_related", ["related_id"], False, "related_id IS NOT NULL"),
        ("ix_rider_cash_ledger_rider", ["rider_id", "created_at"], False, None),
        ("ix_rider_cash_ledger_settled_by", ["settled_by_id"], False, "settled_by_id IS NOT NULL"),
        ("ix_rider_cash_ledger_shift", ["pos_shift_id"], False, "pos_shift_id IS NOT NULL"),
        ("uq_rider_cash_ledger_collection", ["delivery_id"], True, "kind = 'COLLECTION'"),
        ("uq_rider_cash_ledger_reverses", ["reverses_id"], True, "reverses_id IS NOT NULL"),
    ]
    for name, columns, unique, where in ledger_indexes:
        op.create_index(
            name,
            "rider_cash_ledger",
            columns,
            unique=unique,
            postgresql_where=sa.text(where) if where else None,
        )
    op.execute(GUARD)
    op.execute(
        "CREATE TRIGGER rider_cash_ledger_guard BEFORE UPDATE OR DELETE ON rider_cash_ledger "
        "FOR EACH ROW EXECUTE FUNCTION rider_cash_ledger_guard()"
    )
    op.execute(NO_TRUNCATE)
    op.execute(
        "CREATE TRIGGER rider_cash_ledger_no_truncate BEFORE TRUNCATE ON rider_cash_ledger "
        "FOR EACH STATEMENT EXECUTE FUNCTION rider_cash_ledger_no_truncate()"
    )

    # ---- the drawer: wider kind, the COD kinds, their source links
    op.alter_column(
        "pos_cash_movements",
        "kind",
        existing_type=sa.VARCHAR(length=8),
        type_=sa.String(length=24),
        existing_nullable=False,
    )
    _swap_check("pos_cash_movements", "ck_pos_cash_movements_kind", "kind", CASH_KINDS)
    op.add_column("pos_cash_movements", sa.Column("rider_cash_entry_id", sa.Uuid(), nullable=True))
    op.add_column("pos_cash_movements", sa.Column("order_id", sa.Uuid(), nullable=True))
    _add_fk(
        "pos_cash_movements",
        "fk_pos_cash_movements_rider_cash_entry_id_rider_cash_ledger",
        "rider_cash_entry_id",
        "rider_cash_ledger",
    )
    _add_fk("pos_cash_movements", "fk_pos_cash_movements_order_id_orders", "order_id", "orders")
    _add_checks("pos_cash_movements", MOVEMENT_CHECKS)

    # ---- staff idempotency keys
    op.alter_column("idempotency_keys", "customer_id", existing_type=sa.UUID(), nullable=True)
    op.add_column("idempotency_keys", sa.Column("admin_user_id", sa.Uuid(), nullable=True))
    op.add_column("idempotency_keys", sa.Column("subject_id", sa.Uuid(), nullable=True))
    _add_fk(
        "idempotency_keys",
        "fk_idempotency_keys_admin_user_id_admin_users",
        "admin_user_id",
        "admin_users",
        " ON DELETE CASCADE",
    )
    _add_checks(
        "idempotency_keys", {"ck_idempotency_keys_one_owner": "(customer_id IS NULL) <> (admin_user_id IS NULL)"}
    )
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

    # ---- indexes on existing tables: CONCURRENTLY (each commits on its own)
    create_index_concurrently(
        "ix_riders_holding_cash",
        "riders",
        ["home_outlet_id", "cash_in_hand_paise DESC", "id"],
        where="cash_in_hand_paise > 0",
    )
    create_index_concurrently(
        "ix_riders_cash_aging",
        "riders",
        ["cash_held_since"],
        where="cash_held_since IS NOT NULL AND cash_hold_alerted_at IS NULL",
    )
    create_index_concurrently(
        "uq_pos_cash_movements_rider_cash",
        "pos_cash_movements",
        ["rider_cash_entry_id"],
        unique=True,
        where="rider_cash_entry_id IS NOT NULL",
    )
    create_index_concurrently(
        "uq_pos_cash_movements_order", "pos_cash_movements", ["order_id"], unique=True, where="order_id IS NOT NULL"
    )
    create_index_concurrently(
        "uq_idempotency_keys_admin_scope_subject_key",
        "idempotency_keys",
        ["admin_user_id", "scope", "subject_id", "key"],
        unique=True,
        where="admin_user_id IS NOT NULL",
    )


def downgrade() -> None:
    for name in (
        "uq_idempotency_keys_admin_scope_subject_key",
        "uq_pos_cash_movements_order",
        "uq_pos_cash_movements_rider_cash",
        "ix_riders_cash_aging",
        "ix_riders_holding_cash",
    ):
        drop_index_concurrently(name)  # each commits on its own, before the rest
    for code in GRANTS:
        for table, column in (
            ("user_permission_overrides", "permission_code"),
            ("role_permissions", "permission_code"),
        ):
            op.execute(sa.text(f"DELETE FROM {table} WHERE {column} = :c").bindparams(c=code))  # noqa: S608 - constants
        op.execute(sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=code))

    op.execute("DELETE FROM idempotency_keys WHERE admin_user_id IS NOT NULL")
    _swap_check("idempotency_keys", "ck_idempotency_keys_scope", "scope", OLD_SCOPES)
    op.execute("ALTER TABLE idempotency_keys DROP CONSTRAINT ck_idempotency_keys_one_owner")
    op.execute("ALTER TABLE idempotency_keys DROP CONSTRAINT fk_idempotency_keys_admin_user_id_admin_users")
    op.drop_column("idempotency_keys", "subject_id")
    op.drop_column("idempotency_keys", "admin_user_id")
    op.alter_column("idempotency_keys", "customer_id", existing_type=sa.UUID(), nullable=False)

    for name in MOVEMENT_CHECKS:
        op.execute(f"ALTER TABLE pos_cash_movements DROP CONSTRAINT {name}")
    op.execute("ALTER TABLE pos_cash_movements DROP CONSTRAINT fk_pos_cash_movements_order_id_orders")
    op.execute(
        "ALTER TABLE pos_cash_movements DROP CONSTRAINT fk_pos_cash_movements_rider_cash_entry_id_rider_cash_ledger"
    )
    op.drop_column("pos_cash_movements", "order_id")
    op.drop_column("pos_cash_movements", "rider_cash_entry_id")
    _swap_check("pos_cash_movements", "ck_pos_cash_movements_kind", "kind", OLD_CASH_KINDS)  # fails if COD rows exist
    op.alter_column(
        "pos_cash_movements",
        "kind",
        existing_type=sa.String(length=24),
        type_=sa.VARCHAR(length=8),
        existing_nullable=False,
    )

    op.drop_table("rider_cash_ledger")  # its indexes and triggers go with it
    op.execute("DROP FUNCTION rider_cash_ledger_no_truncate()")
    op.execute("DROP FUNCTION rider_cash_ledger_guard()")
    for name in RIDER_CHECKS:
        op.execute(f"ALTER TABLE riders DROP CONSTRAINT {name}")
    for column in ("cash_hold_alerted_at", "cash_held_since", "shortfall_open_paise", "cash_in_hand_paise"):
        op.drop_column("riders", column)
