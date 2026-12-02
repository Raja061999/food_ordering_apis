"""notification deliveries: the delivery log / command state, and the simulated provider (10a-1)

PURPOSE:    Phase 10a-1 (ADR 0048):
            - notification_deliveries: one message on one channel (state, lease, outcome, masked destination,
              provider id); CHECKs for the static lists and the secret rule (a direct message has no params);
              BRIN on created_at; partial indexes for the open backlog, a recipient's messages and the dedupe key;
            - mock_notify_messages / mock_notify_control: the SIMULATED provider's own tables (dev / test / demos).
            Every table is NEW and empty: plain CREATE INDEX inside the migration's transaction (nothing to lock).
LAYER:      migrations
Revision:   0050  (down: 0049)
Created:    2026-12-02

DOWNGRADE: drops the three tables (the delivery log is lost: dev-DB only; from the first shared deployment on a
migration is immutable and fixes go in new revisions).

Checklist (see alembic/README.md):
  - new tables only: indexes created with the table (no CONCURRENTLY needed on an empty table)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0050"
down_revision: str | Sequence[str] | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen here (a migration never imports a changing enum).
STATES = ("QUEUED", "SENDING", "SENT", "FAILED", "EXPIRED", "SKIPPED")
CHANNELS = ("sms", "email", "push", "whatsapp", "in_app")
EVENTS = (
    "OTP",
    "POS_WALLET_OTP",
    "ORDER_PLACED",
    "ORDER_CONFIRMED",
    "ORDER_OUT_FOR_DELIVERY",
    "ORDER_DELIVERED",
    "ORDER_CANCELLED",
    "REFUND_PROCESSED",
    "ADMIN_INVITE",
    "TEST",
)
REASONS = (
    "NO_DESTINATION",
    "RECIPIENT_GONE",
    "NO_PROVIDER",
    "INVALID_DESTINATION",
    "RENDER_ERROR",
    "PROVIDER_REJECTED",
    "RETRIES_EXHAUSTED",
    "EXPIRED",
    "NOT_CALLED",
    "PROVIDER_UNAVAILABLE",
)
KINDS = ("customer", "admin")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ('" + "', '".join(values) + "')"


def upgrade() -> None:
    op.create_table(
        "notification_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("channel", sa.String(12), nullable=False),
        sa.Column("recipient_kind", sa.String(8), nullable=True),
        sa.Column("recipient_id", sa.Uuid(), nullable=True),
        sa.Column("direct", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("params", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("dedupe_key", sa.String(120), nullable=True),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(24), nullable=True),
        sa.Column("provider_code", sa.String(40), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("destination_masked", sa.String(64), nullable=True),
        sa.Column("provider", sa.String(20), nullable=True),
        sa.Column("provider_message_id", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("state", STATES), name="state"),
        sa.CheckConstraint(_in("channel", CHANNELS), name="channel"),
        sa.CheckConstraint(_in("event", EVENTS), name="event"),
        sa.CheckConstraint(f"reason IS NULL OR {_in('reason', REASONS)}", name="reason"),
        sa.CheckConstraint(f"recipient_kind IS NULL OR {_in('recipient_kind', KINDS)}", name="recipient_kind"),
        sa.CheckConstraint("(recipient_kind IS NULL) = (recipient_id IS NULL)", name="recipient_pair"),
        sa.CheckConstraint("direct OR recipient_id IS NOT NULL", name="queued_has_recipient"),
        sa.CheckConstraint("NOT direct OR params = '{}'::jsonb", name="direct_has_no_params"),
        sa.CheckConstraint("attempts >= 0", name="attempts"),
        sa.CheckConstraint("state <> 'SENT' OR sent_at IS NOT NULL", name="sent_has_time"),
        sa.CheckConstraint("state <> 'SENDING' OR claimed_until IS NOT NULL", name="sending_has_lease"),
        sa.PrimaryKeyConstraint("id", name="pk_notification_deliveries"),
    )
    op.create_index(
        "ix_notification_deliveries_created_brin", "notification_deliveries", ["created_at"], postgresql_using="brin"
    )
    op.create_index(
        "ix_notification_deliveries_open",
        "notification_deliveries",
        ["channel", "created_at"],
        postgresql_where=sa.text("state IN ('QUEUED', 'SENDING')"),
    )
    op.create_index(
        "ix_notification_deliveries_recipient",
        "notification_deliveries",
        ["recipient_kind", "recipient_id", sa.text("id DESC")],
        postgresql_where=sa.text("recipient_id IS NOT NULL"),
    )
    op.create_index(
        "uq_notification_deliveries_dedupe",
        "notification_deliveries",
        ["dedupe_key", "channel"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )

    op.create_table(
        "mock_notify_messages",
        sa.Column("idempotency_key", sa.String(80), nullable=False),
        sa.Column("provider_message_id", sa.String(80), nullable=False),
        sa.Column("channel", sa.String(12), nullable=False),
        sa.Column("destination_masked", sa.String(64), nullable=False),
        sa.Column("body_sha256", sa.String(64), nullable=False),
        sa.Column("calls", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("idempotency_key", name="pk_mock_notify_messages"),
    )
    op.create_table(
        "mock_notify_control",
        sa.Column("channel", sa.String(12), nullable=False),
        sa.Column("down", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("reject", sa.Boolean(), server_default="false", nullable=False),
        sa.CheckConstraint(_in("channel", CHANNELS), name="channel"),
        sa.CheckConstraint("latency_ms BETWEEN 0 AND 60000", name="latency"),
        sa.PrimaryKeyConstraint("channel", name="pk_mock_notify_control"),
    )


def downgrade() -> None:
    op.drop_table("mock_notify_control")
    op.drop_table("mock_notify_messages")
    op.drop_index("uq_notification_deliveries_dedupe", table_name="notification_deliveries")
    op.drop_index("ix_notification_deliveries_recipient", table_name="notification_deliveries")
    op.drop_index("ix_notification_deliveries_open", table_name="notification_deliveries")
    op.drop_index("ix_notification_deliveries_created_brin", table_name="notification_deliveries")
    op.drop_table("notification_deliveries")
