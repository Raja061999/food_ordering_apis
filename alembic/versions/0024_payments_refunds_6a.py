"""payments refunds 6a

PURPOSE:    Phase 6a: the real provider, webhooks and refunds (ADR 0026 / 0027).
            - refunds: one row per (order, order version) or per late capture; UNIQUE idempotency_key (also the
              provider's key), partial "open" index (the refund job's work list), order / intent / provider-ref indexes.
            - payment_webhook_events: provider event ids already accepted (replay protection), pruned by age.
            - mock_gateway_refunds + mock_gateway_control.refunds_fail: the mock provider's refunds (dev / test).
            - payment_intents: refunded_paise (constant default: metadata-only) + CHECK refunded_bounds; the gateway
              CHECK gains 'razorpay'. Both CHECKs are added NOT VALID and VALIDATED in their own autocommit
              transaction (no scan under the exclusive lock). New tables: plain indexes.
LAYER:      migrations
Revision:   0024  (down: 0023)
Created:    2026-10-25

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GATEWAYS_OLD = ("mock", "disabled")
GATEWAYS_NEW = ("mock", "disabled", "razorpay")


def _gateway_check(values: tuple[str, ...]) -> None:
    op.execute("ALTER TABLE payment_intents DROP CONSTRAINT ck_payment_intents_gateway")
    listed = ", ".join(f"'{v}'" for v in values)
    op.execute(
        f"ALTER TABLE payment_intents ADD CONSTRAINT ck_payment_intents_gateway CHECK (gateway IN ({listed})) NOT VALID"
    )


def upgrade() -> None:
    op.create_table(
        "payment_webhook_events",
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("provider", "event_id", name=op.f("pk_payment_webhook_events")),
    )
    op.create_index("ix_payment_webhook_events_received", "payment_webhook_events", ["received_at"], unique=False)
    op.create_table(
        "mock_gateway_refunds",
        sa.Column("ref", sa.String(length=64), nullable=False),
        sa.Column("payment_ref", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=80), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('PROCESSED', 'FAILED')", name=op.f("ck_mock_gateway_refunds_status")),
        sa.ForeignKeyConstraint(
            ["payment_ref"],
            ["mock_gateway_payments.ref"],
            name=op.f("fk_mock_gateway_refunds_payment_ref_mock_gateway_payments"),
        ),
        sa.PrimaryKeyConstraint("ref", name=op.f("pk_mock_gateway_refunds")),
    )
    op.create_index("ix_mock_gateway_refunds_payment", "mock_gateway_refunds", ["payment_ref"], unique=False)
    op.create_index("uq_mock_gateway_refunds_key", "mock_gateway_refunds", ["idempotency_key"], unique=True)
    op.create_table(
        "refunds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("order_version", sa.Integer(), nullable=True),
        sa.Column("payment_intent_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=80), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("provider_ref", sa.String(length=64), nullable=True),
        sa.Column("failure_code", sa.String(length=40), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(kind = 'ORDER') = (order_id IS NOT NULL AND order_version IS NOT NULL)",
            name=op.f("ck_refunds_order_kind"),
        ),
        sa.CheckConstraint("kind IN ('ORDER', 'LATE_CAPTURE')", name=op.f("ck_refunds_kind")),
        sa.CheckConstraint(
            "status IN ('REQUESTED', 'PROCESSING', 'SUCCEEDED', 'FAILED')", name=op.f("ck_refunds_status")
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_refunds_amount_positive")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_refunds_order_id_orders")),
        sa.ForeignKeyConstraint(
            ["payment_intent_id"], ["payment_intents.id"], name=op.f("fk_refunds_payment_intent_id_payment_intents")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_refunds")),
    )
    op.create_index("ix_refunds_intent", "refunds", ["payment_intent_id"], unique=False)
    op.create_index(
        "ix_refunds_open",
        "refunds",
        ["status", "claimed_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('REQUESTED', 'PROCESSING')"),
    )
    op.create_index(
        "ix_refunds_order", "refunds", ["order_id"], unique=False, postgresql_where=sa.text("order_id IS NOT NULL")
    )
    op.create_index("uq_refunds_idempotency_key", "refunds", ["idempotency_key"], unique=True)
    op.create_index(
        "uq_refunds_provider_ref",
        "refunds",
        ["provider_ref"],
        unique=True,
        postgresql_where=sa.text("provider_ref IS NOT NULL"),
    )
    op.add_column(
        "mock_gateway_control", sa.Column("refunds_fail", sa.Boolean(), server_default="false", nullable=False)
    )
    op.add_column("payment_intents", sa.Column("refunded_paise", sa.Integer(), server_default="0", nullable=False))
    op.execute("SET LOCAL lock_timeout = '5s'")
    _gateway_check(GATEWAYS_NEW)
    op.execute(
        "ALTER TABLE payment_intents ADD CONSTRAINT ck_payment_intents_refunded_bounds"
        " CHECK (refunded_paise >= 0 AND refunded_paise <= amount_paise) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE payment_intents VALIDATE CONSTRAINT ck_payment_intents_gateway")
        op.execute("ALTER TABLE payment_intents VALIDATE CONSTRAINT ck_payment_intents_refunded_bounds")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE payment_intents DROP CONSTRAINT ck_payment_intents_refunded_bounds")
    _gateway_check(GATEWAYS_OLD)  # NOT VALID: razorpay rows (if any) stay readable
    op.drop_column("payment_intents", "refunded_paise")
    op.drop_column("mock_gateway_control", "refunds_fail")
    op.drop_index("uq_refunds_provider_ref", table_name="refunds", postgresql_where=sa.text("provider_ref IS NOT NULL"))
    op.drop_index("uq_refunds_idempotency_key", table_name="refunds")
    op.drop_index("ix_refunds_order", table_name="refunds", postgresql_where=sa.text("order_id IS NOT NULL"))
    op.drop_index(
        "ix_refunds_open", table_name="refunds", postgresql_where=sa.text("status IN ('REQUESTED', 'PROCESSING')")
    )
    op.drop_index("ix_refunds_intent", table_name="refunds")
    op.drop_table("refunds")
    op.drop_index("uq_mock_gateway_refunds_key", table_name="mock_gateway_refunds")
    op.drop_index("ix_mock_gateway_refunds_payment", table_name="mock_gateway_refunds")
    op.drop_table("mock_gateway_refunds")
    op.drop_index("ix_payment_webhook_events_received", table_name="payment_webhook_events")
    op.drop_table("payment_webhook_events")
