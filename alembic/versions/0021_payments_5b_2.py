"""payments 5b-2

PURPOSE:    Phase 5b-2: online payment inside checkout.
            - payment_intents: OUR record of a saga's payment. UNIQUE checkout_saga_id (idempotent create, lookup by
              saga), UNIQUE (gateway, gateway_ref) (the provider's notification names it), partial (created_at) WHERE
              needs_refund (late captures: alert + Phase 6 refund queue), (customer_id) FK index. CHECK
              needs_refund -> CAPTURED.
            - mock_gateway_payments / mock_gateway_control: the MOCK provider's own ledger + outage switch (dev/test;
              prod refuses PAYMENT_GATEWAY=mock). One control row (id = 1) is seeded.
            - checkout_sagas.failure varchar(24) -> varchar(32) (PAYMENT_GATEWAY_UNAVAILABLE is 27 characters;
              metadata-only). The state / failure CHECKs gain PAYMENT_PENDING, PAYMENT_CAPTURED and PAYMENT_FAILED /
              PAYMENT_TIMEOUT / PAYMENT_GATEWAY_UNAVAILABLE (swapped NOT VALID, then VALIDATED in their own autocommit
              transaction: no scan under the exclusive lock), and the RULE "one live checkout per customer"
              (partial UNIQUE (customer_id) WHERE state is not terminal), built CONCURRENTLY.
LAYER:      migrations
Revision:   0021  (down: 0020)
Created:    2026-10-24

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

STATES_OLD = ("PRICED", "STOCK_RESERVED", "COUPON_RESERVED", "ORDER_PLACED", "COMPLETED", "COMPENSATING", "FAILED")
STATES_NEW = (*STATES_OLD[:3], "PAYMENT_PENDING", "PAYMENT_CAPTURED", *STATES_OLD[3:])
FAILURES_OLD = (
    "COUPON_LIMIT_REACHED",
    "COUPON_INVALID",
    "COUPON_EXPIRED",
    "CART_CHANGED",
    "OUT_OF_STOCK",
    "DEADLINE_EXCEEDED",
)
FAILURES_NEW = (*FAILURES_OLD, "PAYMENT_FAILED", "PAYMENT_TIMEOUT", "PAYMENT_GATEWAY_UNAVAILABLE")


def _in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _swap_checks(states: tuple[str, ...], failures: tuple[str, ...]) -> None:
    """Replace the two CHECKs, NOT VALID (brief lock, no scan); the caller validates (or not) afterwards."""
    op.execute("ALTER TABLE checkout_sagas DROP CONSTRAINT ck_checkout_sagas_state")
    op.execute(
        f"ALTER TABLE checkout_sagas ADD CONSTRAINT ck_checkout_sagas_state CHECK (state IN {_in(states)}) NOT VALID"
    )
    op.execute("ALTER TABLE checkout_sagas DROP CONSTRAINT ck_checkout_sagas_failure")
    op.execute(
        "ALTER TABLE checkout_sagas ADD CONSTRAINT ck_checkout_sagas_failure"
        f" CHECK (failure IS NULL OR failure IN {_in(failures)}) NOT VALID"
    )


revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mock_gateway_control",
        sa.Column("id", sa.SmallInteger(), nullable=False),
        sa.Column("down", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_mock_gateway_control_single_row")),
        sa.CheckConstraint("latency_ms >= 0", name=op.f("ck_mock_gateway_control_latency")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mock_gateway_control")),
    )
    op.create_table(
        "mock_gateway_payments",
        sa.Column("ref", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=80), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('REQUIRES_PAYMENT', 'CAPTURED', 'FAILED', 'VOIDED')",
            name=op.f("ck_mock_gateway_payments_status"),
        ),
        sa.PrimaryKeyConstraint("ref", name=op.f("pk_mock_gateway_payments")),
    )
    op.create_index("uq_mock_gateway_payments_key", "mock_gateway_payments", ["idempotency_key"], unique=True)
    op.create_table(
        "payment_intents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("checkout_saga_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("gateway", sa.String(length=16), nullable=False),
        sa.Column("gateway_ref", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("pay_url", sa.String(length=300), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("needs_refund", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("failure_code", sa.String(length=40), nullable=True),
        sa.Column("trace_carrier", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "NOT needs_refund OR status = 'CAPTURED'", name=op.f("ck_payment_intents_refund_only_when_captured")
        ),
        sa.CheckConstraint("gateway IN ('mock', 'disabled')", name=op.f("ck_payment_intents_gateway")),
        sa.CheckConstraint(
            "status IN ('CREATED', 'PENDING', 'AUTHORIZED', 'CAPTURED', 'FAILED', 'VOIDED', 'PARTIALLY_REFUNDED',"
            " 'REFUNDED')",
            name=op.f("ck_payment_intents_status"),
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_payment_intents_amount_positive")),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"], name=op.f("fk_payment_intents_customer_id_customers")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_intents")),
    )
    op.create_index("ix_payment_intents_customer", "payment_intents", ["customer_id"], unique=False)
    op.create_index(
        "ix_payment_intents_needs_refund",
        "payment_intents",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("needs_refund"),
    )
    op.create_index("uq_payment_intents_gateway_ref", "payment_intents", ["gateway", "gateway_ref"], unique=True)
    op.create_index("uq_payment_intents_saga", "payment_intents", ["checkout_saga_id"], unique=True)
    op.execute("INSERT INTO mock_gateway_control (id, down, latency_ms) VALUES (1, false, 0) ON CONFLICT DO NOTHING")
    op.execute("SET LOCAL lock_timeout = '5s'")
    # PAYMENT_GATEWAY_UNAVAILABLE is 27 characters: widen varchar(24) -> varchar(32) (metadata-only, no rewrite)
    op.alter_column("checkout_sagas", "failure", type_=sa.String(32), existing_type=sa.String(24))
    _swap_checks(STATES_NEW, FAILURES_NEW)
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE checkout_sagas VALIDATE CONSTRAINT ck_checkout_sagas_state")
        op.execute("ALTER TABLE checkout_sagas VALIDATE CONSTRAINT ck_checkout_sagas_failure")
    create_index_concurrently(
        "uq_checkout_sagas_customer_live",
        "checkout_sagas",
        ["customer_id"],
        unique=True,
        where="state NOT IN ('COMPLETED', 'FAILED')",
    )


def downgrade() -> None:
    drop_index_concurrently("uq_checkout_sagas_customer_live")
    op.execute("SET LOCAL lock_timeout = '5s'")
    # back to the 5b-1 lists, NOT VALID (rows with payment states stay readable; nothing is rewritten)
    _swap_checks(STATES_OLD, FAILURES_OLD)
    # a longer failure can only exist in rows the 5b-1 CHECK no longer validates; shortening would fail on them
    op.execute("UPDATE checkout_sagas SET failure = 'DEADLINE_EXCEEDED' WHERE length(failure) > 24")
    op.alter_column("checkout_sagas", "failure", type_=sa.String(24), existing_type=sa.String(32))
    op.drop_index("uq_payment_intents_saga", table_name="payment_intents")
    op.drop_index("uq_payment_intents_gateway_ref", table_name="payment_intents")
    op.drop_index(
        "ix_payment_intents_needs_refund", table_name="payment_intents", postgresql_where=sa.text("needs_refund")
    )
    op.drop_index("ix_payment_intents_customer", table_name="payment_intents")
    op.drop_table("payment_intents")
    op.drop_index("uq_mock_gateway_payments_key", table_name="mock_gateway_payments")
    op.drop_table("mock_gateway_payments")
    op.drop_table("mock_gateway_control")
