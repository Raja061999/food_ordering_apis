"""Auth tables: customers, admin_users, auth_sessions, otp_codes.

PURPOSE:    Accounts for both surfaces, refresh-token sessions (rotation + reuse detection) and hashed OTPs (SPEC 2.1).
LAYER:      migrations
Revision:   0002  (down: 0001)

Indexes (all on NEW tables, so plain CREATE INDEX is safe: no traffic yet, see alembic/README.md):
  uq_customers_phone                    login/registration by phone           WHERE deleted_at IS NULL
  uq_customers_email                    login by email     WHERE email IS NOT NULL AND deleted_at IS NULL
  uq_admin_users_email                  admin login by email                  WHERE deleted_at IS NULL
  uq_auth_sessions_refresh_token_hash   refresh lookup + atomic rotate UPDATE
  ix_auth_sessions_subject_active       sessions list / revoke-all            WHERE revoked_at IS NULL
  ix_auth_sessions_family_id            revoke a family / admin "session alive" check
  ix_otp_codes_active_lookup            latest active code per destination+purpose   WHERE consumed_at IS NULL
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACCOUNT_STATUS_CHECK = "status IN ('PENDING_VERIFICATION', 'ACTIVE', 'DISABLED')"
TS = sa.DateTime(timezone=True)


def _account_columns() -> list[sa.Column[Any]]:
    """Columns shared by customers and admin_users (AuthSubjectMixin + Timestamp/SoftDelete/Audit mixins)."""
    return [
        sa.Column("password_hash", sa.String(255), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("token_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("last_login_at", TS, nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", TS, nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("phone", sa.String(16), nullable=False),
        sa.Column("email", sa.String(254), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("phone_verified_at", TS, nullable=True),
        *_account_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_customers"),
        sa.CheckConstraint(ACCOUNT_STATUS_CHECK, name="ck_customers_status"),
    )
    op.create_index(
        "uq_customers_phone", "customers", ["phone"], unique=True, postgresql_where=sa.text("deleted_at IS NULL")
    )
    op.create_index(
        "uq_customers_email",
        "customers",
        ["email"],
        unique=True,
        postgresql_where=sa.text("email IS NOT NULL AND deleted_at IS NULL"),
    )

    op.create_table(
        "admin_users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("phone", sa.String(16), nullable=True),
        sa.Column("is_superuser", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("twofa_enabled", sa.Boolean(), server_default="false", nullable=False),
        *_account_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_admin_users"),
        sa.CheckConstraint(ACCOUNT_STATUS_CHECK, name="ck_admin_users_status"),
    )
    op.create_index(
        "uq_admin_users_email", "admin_users", ["email"], unique=True, postgresql_where=sa.text("deleted_at IS NULL")
    )

    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("audience", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("refresh_token_hash", sa.String(64), nullable=False),
        sa.Column("device_name", sa.String(120), nullable=True),
        sa.Column("ip", sa.String(45), nullable=True),
        sa.Column("user_agent", sa.String(400), nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("used_at", TS, nullable=True),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("expires_at", TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_auth_sessions"),
        sa.CheckConstraint("audience IN ('customer', 'admin')", name="ck_auth_sessions_audience"),
    )
    op.create_index("uq_auth_sessions_refresh_token_hash", "auth_sessions", ["refresh_token_hash"], unique=True)
    op.create_index(
        "ix_auth_sessions_subject_active",
        "auth_sessions",
        ["audience", "subject_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index("ix_auth_sessions_family_id", "auth_sessions", ["family_id"])

    op.create_table(
        "otp_codes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("destination_hash", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("consumed_at", TS, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_otp_codes"),
        sa.CheckConstraint(
            "purpose IN ('REGISTER', 'LOGIN', 'RESET_PASSWORD', 'ADMIN_RESET_PASSWORD', 'ADMIN_2FA')",
            name="ck_otp_codes_purpose",
        ),
        sa.CheckConstraint("attempts >= 0 AND attempts <= max_attempts", name="ck_otp_codes_attempts_bounded"),
    )
    op.create_index(
        "ix_otp_codes_active_lookup",
        "otp_codes",
        ["destination_hash", "purpose", sa.text("created_at DESC")],
        postgresql_where=sa.text("consumed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("otp_codes")
    op.drop_table("auth_sessions")
    op.drop_table("admin_users")
    op.drop_table("customers")
