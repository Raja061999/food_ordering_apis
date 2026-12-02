"""action_tokens (single-use link tokens, admin invites) + INVITED account status.

PURPOSE:    Admin onboarding uses a 48 h single-use invite link instead of the 5-minute reset OTP. Accounts created
            by an admin are INVITED until the invite is accepted.
LAYER:      migrations
Revision:   0007  (down: 0006)

Indexes (new table):
  uq_action_tokens_token_hash     accept-invite lookup + atomic claim UPDATE
  ix_action_tokens_pending        resend: consume a subject's pending tokens of one purpose   WHERE used_at IS NULL
Status CHECKs on customers / admin_users are recreated with INVITED (instant: tables are small; in prod use
`ADD CONSTRAINT ... NOT VALID` + `VALIDATE CONSTRAINT` if they are large).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "status IN ('PENDING_VERIFICATION', 'ACTIVE', 'DISABLED')"
NEW = "status IN ('PENDING_VERIFICATION', 'INVITED', 'ACTIVE', 'DISABLED')"
TS = sa.DateTime(timezone=True)


def _status_check(check: str) -> None:
    for table in ("customers", "admin_users"):
        op.drop_constraint(op.f(f"ck_{table}_status"), table, type_="check")  # op.f: name is final, no convention
        op.create_check_constraint("status", table, check)  # naming convention -> ck_<table>_status


def upgrade() -> None:
    op.create_table(
        "action_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_action_tokens"),
        sa.CheckConstraint("purpose IN ('admin_invite')", name="purpose"),
    )
    op.create_index("uq_action_tokens_token_hash", "action_tokens", ["token_hash"], unique=True)
    op.create_index(
        "ix_action_tokens_pending",
        "action_tokens",
        ["purpose", "subject_id"],
        postgresql_where=sa.text("used_at IS NULL"),
    )
    _status_check(NEW)


def downgrade() -> None:
    # INVITED accounts cannot exist under the old CHECK: they never set a password, so disable them.
    op.execute("UPDATE admin_users SET status = 'DISABLED' WHERE status = 'INVITED'")
    _status_check(OLD)
    op.drop_table("action_tokens")
