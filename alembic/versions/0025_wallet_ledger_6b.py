"""wallet ledger 6b

PURPOSE:    Phase 6b: the wallet (ADR 0028).
            - wallet_accounts (customer: stored balance, CHECK >= 0; system: derived balance, never locked; the four
              system accounts are seeded), ledger_entries + ledger_lines (append-only DOUBLE ENTRY), wallet_topups,
              wallet_adjustments (maker-checker: CHECK decided_by <> requested_by). New tables: plain indexes.
            - Database-enforced ledger rules: a trigger refuses UPDATE / DELETE on entries and lines; a DEFERRABLE
              INITIALLY DEFERRED constraint trigger refuses, at COMMIT, any entry whose lines do not sum to 0.
            - checkout_sagas: wallet_paise / wallet_entry_id; state CHECK + WALLET_DEBITED; failure CHECK +
              INSUFFICIENT_WALLET_BALANCE.
            - payment_intents: purpose (CHECKOUT | TOPUP), wallet_topup_id, checkout_saga_id nullable, CHECK
              purpose_target. refunds: destination (GATEWAY | WALLET), payment_intent_id nullable.
            - orders: refund_to_wallet. idempotency_keys: scope + 'wallet'.
            - Every CHECK is added / swapped NOT VALID, then VALIDATED in its own autocommit transaction; every new
              column has a constant default (metadata-only).
            - The partial UNIQUE index on payment_intents(wallet_topup_id) is built CONCURRENTLY in 0026.
LAYER:      migrations
Revision:   0025  (down: 0024)
Created:    2026-10-26  # 2026-10-26 04:49:54.320467+00:00

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES_OLD = (
    "PRICED",
    "STOCK_RESERVED",
    "COUPON_RESERVED",
    "PAYMENT_PENDING",
    "PAYMENT_CAPTURED",
    "ORDER_PLACED",
    "COMPLETED",
    "COMPENSATING",
    "FAILED",
)
STATES_NEW = (*STATES_OLD[:3], "WALLET_DEBITED", *STATES_OLD[3:])
FAILURES_OLD = (
    "COUPON_LIMIT_REACHED",
    "COUPON_INVALID",
    "COUPON_EXPIRED",
    "CART_CHANGED",
    "OUT_OF_STOCK",
    "DEADLINE_EXCEEDED",
    "PAYMENT_FAILED",
    "PAYMENT_TIMEOUT",
    "PAYMENT_GATEWAY_UNAVAILABLE",
)
FAILURES_NEW = (*FAILURES_OLD, "INSUFFICIENT_WALLET_BALANCE")
SCOPES_OLD = ("checkout", "order")
SCOPES_NEW = (*SCOPES_OLD, "wallet")
VALIDATE = (
    ("checkout_sagas", "ck_checkout_sagas_state"),
    ("checkout_sagas", "ck_checkout_sagas_failure"),
    ("idempotency_keys", "ck_idempotency_keys_scope"),
    ("payment_intents", "ck_payment_intents_purpose_target"),
    ("refunds", "ck_refunds_destination"),
    ("refunds", "ck_refunds_gateway_has_intent"),
)

# RULE (ADR 0028): the ledger is append-only, and every entry balances. Enforced HERE, so no code path (a script, a
# psql session, a future bug) can rewrite history or post half an entry.
LEDGER_TRIGGERS = (
    """
CREATE FUNCTION ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger rows are append-only (% on %)', TG_OP, TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
END $$
""",
    """
CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only()
""",
    """
CREATE TRIGGER ledger_lines_append_only BEFORE UPDATE OR DELETE ON ledger_lines
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only()
""",
    """
CREATE FUNCTION ledger_entry_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE total bigint; n int;
BEGIN
    SELECT coalesce(sum(amount_paise), 0), count(*) INTO total, n FROM ledger_lines WHERE entry_id = NEW.entry_id;
    IF total <> 0 OR n < 2 THEN
        RAISE EXCEPTION 'ledger entry % is not balanced (sum %, % lines)', NEW.entry_id, total, n
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$
""",
    """
CREATE CONSTRAINT TRIGGER ledger_lines_balanced AFTER INSERT ON ledger_lines
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger_entry_balanced()
""",
)
DROP_LEDGER_TRIGGERS = (
    "DROP TRIGGER IF EXISTS ledger_lines_balanced ON ledger_lines",
    "DROP FUNCTION IF EXISTS ledger_entry_balanced()",
    "DROP TRIGGER IF EXISTS ledger_lines_append_only ON ledger_lines",
    "DROP TRIGGER IF EXISTS ledger_entries_append_only ON ledger_entries",
    "DROP FUNCTION IF EXISTS ledger_append_only()",
)


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _checks(states: tuple[str, ...], failures: tuple[str, ...], scopes: tuple[str, ...]) -> None:
    """Swap the three CHECKs, NOT VALID (brief lock, no scan); validated afterwards in their own transaction."""
    for table, name, expr in (
        ("checkout_sagas", "ck_checkout_sagas_state", f"state IN {_in(states)}"),
        ("checkout_sagas", "ck_checkout_sagas_failure", f"failure IS NULL OR failure IN {_in(failures)}"),
        ("idempotency_keys", "ck_idempotency_keys_scope", f"scope IN {_in(scopes)}"),
    ):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")


def upgrade() -> None:
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("idempotency_key", sa.String(length=100), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("reference_type", sa.String(length=24), nullable=False),
        sa.Column("reference_id", sa.Uuid(), nullable=False),
        sa.Column("actor_type", sa.String(length=12), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("memo", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "kind IN ('TOPUP', 'ORDER_PAYMENT', 'ORDER_PAYMENT_REVERSAL', 'REFUND', 'ADJUSTMENT')",
            name=op.f("ck_ledger_entries_kind"),
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_ledger_entries_amount_positive")),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"], name=op.f("fk_ledger_entries_customer_id_customers")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_entries")),
    )
    op.create_index(
        "ix_ledger_entries_customer_created",
        "ledger_entries",
        ["customer_id", sa.literal_column("created_at DESC"), sa.literal_column("id DESC")],
        unique=False,
    )
    op.create_index("ix_ledger_entries_reference", "ledger_entries", ["reference_type", "reference_id"], unique=False)
    op.create_index("uq_ledger_entries_idempotency_key", "ledger_entries", ["idempotency_key"], unique=True)
    op.create_table(
        "wallet_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=True),
        sa.Column("code", sa.String(length=24), nullable=True),
        sa.Column("balance_paise", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(kind = 'CUSTOMER') = (customer_id IS NOT NULL) AND (kind = 'SYSTEM') = (code IS NOT NULL)",
            name=op.f("ck_wallet_accounts_owner"),
        ),
        sa.CheckConstraint(
            "code IS NULL OR code IN ('GATEWAY_CLEARING', 'SALES', 'REFUNDS', 'ADJUSTMENTS')",
            name=op.f("ck_wallet_accounts_code"),
        ),
        sa.CheckConstraint(
            "kind <> 'CUSTOMER' OR balance_paise >= 0", name=op.f("ck_wallet_accounts_balance_not_negative")
        ),
        sa.CheckConstraint(
            "kind <> 'SYSTEM' OR balance_paise = 0", name=op.f("ck_wallet_accounts_system_balance_unstored")
        ),
        sa.CheckConstraint("kind IN ('CUSTOMER', 'SYSTEM')", name=op.f("ck_wallet_accounts_kind")),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"], name=op.f("fk_wallet_accounts_customer_id_customers")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wallet_accounts")),
    )
    op.create_index(
        "uq_wallet_accounts_code",
        "wallet_accounts",
        ["code"],
        unique=True,
        postgresql_where=sa.text("code IS NOT NULL"),
    )
    op.create_index(
        "uq_wallet_accounts_customer",
        "wallet_accounts",
        ["customer_id"],
        unique=True,
        postgresql_where=sa.text("customer_id IS NOT NULL"),
    )
    op.create_table(
        "ledger_lines",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount_paise <> 0", name=op.f("ck_ledger_lines_amount_nonzero")),
        sa.ForeignKeyConstraint(
            ["account_id"], ["wallet_accounts.id"], name=op.f("fk_ledger_lines_account_id_wallet_accounts")
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"], ["ledger_entries.id"], name=op.f("fk_ledger_lines_entry_id_ledger_entries")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_lines")),
    )
    op.create_index("ix_ledger_lines_account", "ledger_lines", ["account_id", "created_at"], unique=False)
    op.create_index("ix_ledger_lines_entry", "ledger_lines", ["entry_id"], unique=False)
    op.create_table(
        "wallet_adjustments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("entry_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint(
            "(status = 'APPROVED') = (entry_id IS NOT NULL)", name=op.f("ck_wallet_adjustments_approved_has_entry")
        ),
        sa.CheckConstraint(
            "status IN ('REQUESTED', 'APPROVED', 'REJECTED')", name=op.f("ck_wallet_adjustments_status")
        ),
        sa.CheckConstraint("amount_paise <> 0", name=op.f("ck_wallet_adjustments_amount_nonzero")),
        sa.CheckConstraint(
            "decided_by IS NULL OR decided_by <> requested_by", name=op.f("ck_wallet_adjustments_four_eyes")
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"], name=op.f("fk_wallet_adjustments_customer_id_customers")
        ),
        sa.ForeignKeyConstraint(
            ["entry_id"], ["ledger_entries.id"], name=op.f("fk_wallet_adjustments_entry_id_ledger_entries")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wallet_adjustments")),
    )
    op.create_index("ix_wallet_adjustments_customer", "wallet_adjustments", ["customer_id", "created_at"], unique=False)
    op.create_index(
        "ix_wallet_adjustments_pending",
        "wallet_adjustments",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'REQUESTED'"),
    )
    op.create_table(
        "wallet_topups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("entry_id", sa.Uuid(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(status = 'CREDITED') = (entry_id IS NOT NULL)", name=op.f("ck_wallet_topups_credited_has_entry")
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CREDITED', 'FAILED', 'EXPIRED')", name=op.f("ck_wallet_topups_status")
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_wallet_topups_amount_positive")),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"], name=op.f("fk_wallet_topups_customer_id_customers")),
        sa.ForeignKeyConstraint(
            ["entry_id"], ["ledger_entries.id"], name=op.f("fk_wallet_topups_entry_id_ledger_entries")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wallet_topups")),
    )
    op.create_index("ix_wallet_topups_customer", "wallet_topups", ["customer_id", "created_at"], unique=False)
    op.create_index(
        "ix_wallet_topups_pending",
        "wallet_topups",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.add_column("checkout_sagas", sa.Column("wallet_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("checkout_sagas", sa.Column("wallet_entry_id", sa.Uuid(), nullable=True))
    op.add_column("orders", sa.Column("refund_to_wallet", sa.Boolean(), server_default="false", nullable=False))
    op.add_column(
        "payment_intents", sa.Column("purpose", sa.String(length=10), server_default="CHECKOUT", nullable=False)
    )
    op.add_column("payment_intents", sa.Column("wallet_topup_id", sa.Uuid(), nullable=True))
    op.alter_column("payment_intents", "checkout_saga_id", existing_type=sa.UUID(), nullable=True)
    op.add_column("refunds", sa.Column("destination", sa.String(length=8), server_default="GATEWAY", nullable=False))
    op.alter_column("refunds", "payment_intent_id", existing_type=sa.UUID(), nullable=True)
    op.execute("SET LOCAL lock_timeout = '5s'")
    _checks(STATES_NEW, FAILURES_NEW, SCOPES_NEW)
    op.execute(
        "ALTER TABLE payment_intents ADD CONSTRAINT ck_payment_intents_purpose_target CHECK ("
        "(purpose = 'CHECKOUT') = (checkout_saga_id IS NOT NULL)"
        " AND (purpose = 'TOPUP') = (wallet_topup_id IS NOT NULL)) NOT VALID"
    )
    op.execute(
        "ALTER TABLE refunds ADD CONSTRAINT ck_refunds_destination"
        " CHECK (destination IN ('GATEWAY', 'WALLET')) NOT VALID"
    )
    op.execute(
        "ALTER TABLE refunds ADD CONSTRAINT ck_refunds_gateway_has_intent"
        " CHECK (destination <> 'GATEWAY' OR payment_intent_id IS NOT NULL) NOT VALID"
    )
    for statement in LEDGER_TRIGGERS:
        op.execute(statement)
    op.execute(
        "INSERT INTO wallet_accounts (id, kind, code, balance_paise) SELECT gen_random_uuid(), 'SYSTEM', c, 0"
        " FROM unnest(ARRAY['GATEWAY_CLEARING', 'SALES', 'REFUNDS', 'ADJUSTMENTS']) c ON CONFLICT DO NOTHING"
    )
    with op.get_context().autocommit_block():
        for table, name in VALIDATE:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for statement in DROP_LEDGER_TRIGGERS:
        op.execute(statement)
    op.execute("ALTER TABLE refunds DROP CONSTRAINT ck_refunds_gateway_has_intent")
    op.execute("ALTER TABLE refunds DROP CONSTRAINT ck_refunds_destination")
    op.execute("ALTER TABLE payment_intents DROP CONSTRAINT ck_payment_intents_purpose_target")
    # rows that only 6b can produce cannot satisfy the 6a schema: drop them (dev / test only: before any deployment)
    op.execute("DELETE FROM idempotency_keys WHERE scope = 'wallet'")
    op.execute("DELETE FROM refunds WHERE destination = 'WALLET'")
    op.execute("DELETE FROM payment_intents WHERE purpose = 'TOPUP'")
    op.execute(
        "UPDATE checkout_sagas SET state = 'FAILED', failure = 'DEADLINE_EXCEEDED' WHERE state = 'WALLET_DEBITED'"
    )
    op.execute("UPDATE checkout_sagas SET failure = 'DEADLINE_EXCEEDED' WHERE failure = 'INSUFFICIENT_WALLET_BALANCE'")
    _checks(STATES_OLD, FAILURES_OLD, SCOPES_OLD)
    op.alter_column("refunds", "payment_intent_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("refunds", "destination")
    op.alter_column("payment_intents", "checkout_saga_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("payment_intents", "wallet_topup_id")
    op.drop_column("payment_intents", "purpose")
    op.drop_column("orders", "refund_to_wallet")
    op.drop_column("checkout_sagas", "wallet_entry_id")
    op.drop_column("checkout_sagas", "wallet_paise")
    op.drop_index(
        "ix_wallet_topups_pending", table_name="wallet_topups", postgresql_where=sa.text("status = 'PENDING'")
    )
    op.drop_index("ix_wallet_topups_customer", table_name="wallet_topups")
    op.drop_table("wallet_topups")
    op.drop_index(
        "ix_wallet_adjustments_pending",
        table_name="wallet_adjustments",
        postgresql_where=sa.text("status = 'REQUESTED'"),
    )
    op.drop_index("ix_wallet_adjustments_customer", table_name="wallet_adjustments")
    op.drop_table("wallet_adjustments")
    op.drop_index("ix_ledger_lines_entry", table_name="ledger_lines")
    op.drop_index("ix_ledger_lines_account", table_name="ledger_lines")
    op.drop_table("ledger_lines")
    op.drop_index(
        "uq_wallet_accounts_customer", table_name="wallet_accounts", postgresql_where=sa.text("customer_id IS NOT NULL")
    )
    op.drop_index("uq_wallet_accounts_code", table_name="wallet_accounts", postgresql_where=sa.text("code IS NOT NULL"))
    op.drop_table("wallet_accounts")
    op.drop_index("uq_ledger_entries_idempotency_key", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_reference", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_customer_created", table_name="ledger_entries")
    op.drop_table("ledger_entries")
    with op.get_context().autocommit_block():
        for table, name in VALIDATE[:3]:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
