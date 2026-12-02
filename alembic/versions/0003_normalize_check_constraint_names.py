"""Normalize check-constraint names doubled by the naming convention in 0002.

PURPOSE:    0002 passed full names (e.g. "ck_customers_status") to CheckConstraint, and Alembic applied the
            `ck_%(table_name)s_%(constraint_name)s` convention on top: "ck_customers_ck_customers_status". Model and
            database names disagreed (autogenerate does not compare CHECK constraints, so the drift check missed it).
            From here on, migrations pass the bare name ("status") and let the convention add the prefix once.
LAYER:      migrations
Revision:   0003  (down: 0002)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, correct name)
FIXES = (
    ("customers", "ck_customers_status"),
    ("admin_users", "ck_admin_users_status"),
    ("auth_sessions", "ck_auth_sessions_audience"),
    ("otp_codes", "ck_otp_codes_purpose"),
    ("otp_codes", "ck_otp_codes_attempts_bounded"),
)


def _doubled(table: str, name: str) -> str:
    return f"ck_{table}_{name}"


def upgrade() -> None:
    for table, name in FIXES:
        op.execute(f'ALTER TABLE {table} RENAME CONSTRAINT "{_doubled(table, name)}" TO "{name}"')


def downgrade() -> None:
    for table, name in FIXES:
        op.execute(f'ALTER TABLE {table} RENAME CONSTRAINT "{name}" TO "{_doubled(table, name)}"')
