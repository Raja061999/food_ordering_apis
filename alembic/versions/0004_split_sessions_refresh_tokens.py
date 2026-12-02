"""Split auth_sessions into per-login sessions + per-rotation refresh_tokens.

PURPOSE:    sid becomes the PRIMARY KEY of auth_sessions, so the admin surface can verify its session with a PK
            lookup on every request, and revoking a session is ONE row update. Refresh-token generations move to
            refresh_tokens.
LAYER:      migrations
Revision:   0004  (down: 0003)

Backfill (in place, reversible):
  upgrade   old row-per-token table -> one auth_sessions row per family_id (device/ip/ua from the newest token,
            created_at = first token, expires_at = last token, revoked_at set only if EVERY token was revoked)
            + one refresh_tokens row per old row (replaced_by = the next token of the same family)
  downgrade refresh_tokens joined to auth_sessions -> old row-per-token shape (revoked_at copied from the session)

Indexes (new tables):
  auth_sessions PK (id = sid)             admin per-request session check; revoke by sid
  ix_auth_sessions_subject_active          sessions list / revoke-all     WHERE revoked_at IS NULL
  uq_refresh_tokens_token_hash             refresh lookup + atomic claim UPDATE
  ix_refresh_tokens_session_id             FK: cascade delete, "tokens of a session"
  ix_refresh_tokens_replaced_by            FK self-reference (ON DELETE SET NULL)   WHERE replaced_by IS NOT NULL
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)
AUDIENCE_CHECK = "audience IN ('customer', 'admin')"


def _create_new_tables() -> None:
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("audience", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("device_name", sa.String(120), nullable=True),
        sa.Column("ip", sa.String(45), nullable=True),
        sa.Column("user_agent", sa.String(400), nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("refreshed_at", TS, nullable=True),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("revoked_reason", sa.String(32), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_auth_sessions"),
        sa.CheckConstraint(AUDIENCE_CHECK, name="audience"),  # convention -> ck_auth_sessions_audience
    )
    op.create_index(
        "ix_auth_sessions_subject_active",
        "auth_sessions",
        ["audience", "subject_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS, nullable=True),
        sa.Column("replaced_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_tokens"),
        sa.ForeignKeyConstraint(
            ["session_id"], ["auth_sessions.id"], name="fk_refresh_tokens_session_id_auth_sessions", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["replaced_by"],
            ["refresh_tokens.id"],
            name="fk_refresh_tokens_replaced_by_refresh_tokens",
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
        ),
    )
    op.create_index("uq_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)
    op.create_index("ix_refresh_tokens_session_id", "refresh_tokens", ["session_id"])
    op.create_index(
        "ix_refresh_tokens_replaced_by",
        "refresh_tokens",
        ["replaced_by"],
        postgresql_where=sa.text("replaced_by IS NOT NULL"),
    )


def _create_legacy_table(name: str) -> None:
    """The 0002 row-per-token shape."""
    op.create_table(
        name,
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
        sa.PrimaryKeyConstraint("id", name=f"pk_{name}"),
        sa.CheckConstraint(AUDIENCE_CHECK, name="audience"),  # convention -> ck_<table>_audience
    )


def upgrade() -> None:
    # STEP 1: move the 0002 table out of the way (its index/constraint names are reused below).
    op.rename_table("auth_sessions", "auth_sessions_legacy")
    op.drop_index("uq_auth_sessions_refresh_token_hash", table_name="auth_sessions_legacy")
    op.drop_index("ix_auth_sessions_subject_active", table_name="auth_sessions_legacy")
    op.drop_index("ix_auth_sessions_family_id", table_name="auth_sessions_legacy")
    op.execute("ALTER TABLE auth_sessions_legacy RENAME CONSTRAINT pk_auth_sessions TO pk_auth_sessions_legacy")
    op.execute(
        "ALTER TABLE auth_sessions_legacy "
        "RENAME CONSTRAINT ck_auth_sessions_audience TO ck_auth_sessions_legacy_audience"
    )

    # STEP 2: new shape.
    _create_new_tables()

    # STEP 3: backfill one session per family, then one refresh token per old row.
    op.execute(
        """
        INSERT INTO auth_sessions (id, audience, subject_id, device_name, ip, user_agent,
                                   created_at, refreshed_at, expires_at, revoked_at, revoked_reason)
        SELECT family_id,
               (array_agg(audience ORDER BY created_at DESC))[1],
               (array_agg(subject_id ORDER BY created_at DESC))[1],
               (array_agg(device_name ORDER BY created_at DESC))[1],
               (array_agg(ip ORDER BY created_at DESC))[1],
               (array_agg(user_agent ORDER BY created_at DESC))[1],
               min(created_at),
               CASE WHEN count(*) > 1 THEN max(created_at) END,
               max(expires_at),
               CASE WHEN bool_and(revoked_at IS NOT NULL) THEN max(revoked_at) END,
               CASE WHEN bool_and(revoked_at IS NOT NULL) THEN 'ALL_SESSIONS' END
        FROM auth_sessions_legacy
        GROUP BY family_id
        """
    )
    op.execute(
        """
        INSERT INTO refresh_tokens (id, session_id, family_id, token_hash, created_at, expires_at, used_at, replaced_by)
        SELECT id, family_id, family_id, refresh_token_hash, created_at, expires_at, used_at,
               CASE WHEN used_at IS NOT NULL
                    THEN lead(id) OVER (PARTITION BY family_id ORDER BY created_at, id) END
        FROM auth_sessions_legacy
        """
    )

    # STEP 4: done with the old shape.
    op.drop_table("auth_sessions_legacy")


def downgrade() -> None:
    # STEP 1: old shape under a temporary name, filled from the new tables.
    _create_legacy_table("auth_sessions_legacy")
    op.execute(
        """
        INSERT INTO auth_sessions_legacy (id, family_id, audience, subject_id, refresh_token_hash, device_name, ip,
                                          user_agent, created_at, used_at, revoked_at, expires_at)
        SELECT rt.id, rt.session_id, s.audience, s.subject_id, rt.token_hash, s.device_name, s.ip, s.user_agent,
               rt.created_at, rt.used_at, s.revoked_at, rt.expires_at
        FROM refresh_tokens rt JOIN auth_sessions s ON s.id = rt.session_id
        """
    )
    # STEP 2: drop the new tables, restore the 0002 names, constraints and indexes.
    op.drop_table("refresh_tokens")
    op.drop_table("auth_sessions")
    op.rename_table("auth_sessions_legacy", "auth_sessions")
    op.execute("ALTER TABLE auth_sessions RENAME CONSTRAINT pk_auth_sessions_legacy TO pk_auth_sessions")
    op.execute(
        "ALTER TABLE auth_sessions RENAME CONSTRAINT ck_auth_sessions_legacy_audience TO ck_auth_sessions_audience"
    )
    op.create_index("uq_auth_sessions_refresh_token_hash", "auth_sessions", ["refresh_token_hash"], unique=True)
    op.create_index(
        "ix_auth_sessions_subject_active",
        "auth_sessions",
        ["audience", "subject_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index("ix_auth_sessions_family_id", "auth_sessions", ["family_id"])
