"""scheduler 4b

PURPOSE:    Phase 4b scheduler + retention.
            - scheduler_leader: the fencing epoch per leader lock (bumped on the lock session at every acquisition).
            - scheduler_runs: one row per (job_name, scheduled_for) slot. The UNIQUE index IS the run fence (a run
              starts only by inserting its row); the partial RUNNING index serves "mark earlier epochs ABANDONED".
            - Autovacuum per table for the tables the retention jobs delete from in batches (ADR 0017): vacuum after
              2-5 % dead rows instead of the default 20 %, and vacuum insert-heavy tables early (visibility map ->
              index-only dedupe checks). ALTER TABLE ... SET (...) takes SHARE UPDATE EXCLUSIVE: reads and writes go on.
            No new index on an existing table: every prune walks the PK (UUIDv7 time order) or the heap by TID range.
LAYER:      migrations
Revision:   0016  (down: 0015)
Created:    2026-10-18 08:48:44.716696+00:00

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# table -> storage parameters (documented in ADR 0017 "Autovacuum")
AUTOVACUUM: dict[str, dict[str, str]] = {
    "processed_events": {"autovacuum_vacuum_scale_factor": "0.02", "autovacuum_vacuum_insert_scale_factor": "0.05"},
    "outbox_events": {"autovacuum_vacuum_scale_factor": "0.02", "autovacuum_analyze_scale_factor": "0.05"},
    "consumer_offsets_by_aggregate": {"autovacuum_vacuum_scale_factor": "0.05", "fillfactor": "90"},
    "refresh_tokens": {"autovacuum_vacuum_scale_factor": "0.05"},
    "auth_sessions": {"autovacuum_vacuum_scale_factor": "0.05"},
    "otp_codes": {"autovacuum_vacuum_scale_factor": "0.05"},
}


def upgrade() -> None:
    op.create_table(
        "scheduler_leader",
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("holder", sa.String(length=120), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_scheduler_leader")),
    )
    op.create_table(
        "scheduler_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_name", sa.String(length=80), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("holder", sa.String(length=120), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lag_ms", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "result", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("error", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'TIMED_OUT', 'CANCELLED', 'LOCK_LOST', 'ABANDONED', "
            "'SKIPPED', 'MISSED')",
            name=op.f("ck_scheduler_runs_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scheduler_runs")),
    )
    op.create_index(
        "ix_scheduler_runs_running",
        "scheduler_runs",
        ["epoch"],
        unique=False,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.create_index("uq_scheduler_runs_slot", "scheduler_runs", ["job_name", "scheduled_for"], unique=True)

    op.execute("SET LOCAL lock_timeout = '5s'")  # never queue behind a long transaction on a hot table
    for table, params in AUTOVACUUM.items():
        op.execute(f"ALTER TABLE {table} SET ({', '.join(f'{k} = {v}' for k, v in params.items())})")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, params in AUTOVACUUM.items():
        op.execute(f"ALTER TABLE {table} RESET ({', '.join(params)})")
    op.drop_index("uq_scheduler_runs_slot", table_name="scheduler_runs")
    op.drop_index(
        "ix_scheduler_runs_running", table_name="scheduler_runs", postgresql_where=sa.text("status = 'RUNNING'")
    )
    op.drop_table("scheduler_runs")
    op.drop_table("scheduler_leader")
