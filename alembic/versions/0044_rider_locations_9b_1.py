"""rider_locations: monthly partitioned ping history + partition functions (9b-1)

PURPOSE:    Phase 9b-1 (ADR 0041): `rider_locations`, the project's first declaratively PARTITIONED table (RANGE on
            recorded_at, one partition per UTC month, named rider_locations_yYYYYmMM; no DEFAULT partition), with a
            BRIN index on recorded_at and the PK (rider_id, recorded_at). Two SQL functions own the partition
            lifecycle, so this migration and the scheduled `delivery.location_partitions` job share ONE definition:
            - rider_location_partitions_ensure(months_ahead): the previous, current and next N months exist. A new
              month is built as a plain table and ATTACHed (SHARE UPDATE EXCLUSIVE on the parent: inserts keep
              running), with a CHECK matching its bounds so the attach skips the validation scan;
            - rider_location_partitions_drop(keep_days): months that END before now() - keep_days are detached
              and dropped (a short ACCESS EXCLUSIVE on the parent: the job sets lock_timeout and retries next run).
            Both are SECURITY DEFINER (search_path pinned), EXECUTE revoked from PUBLIC and granted to food_app: the
            DML-only app role runs exactly this DDL as the table's owner, nothing else.
            EDITED before any shared deployment (SECURITY DEFINER added; BRIN autosummarize after EXPLAIN); food_verify
            reset to 0043 and upgraded.
LAYER:      migrations
Revision:   0044  (down: 0043)
Created:    2026-11-17

DOWNGRADE: drops the functions and the table with every partition (the history is disposable: 90-day retention;
the latest positions stay in rider_positions).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa

from alembic import op

revision: str = "0044"
down_revision: str | Sequence[str] | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENSURE = """
CREATE FUNCTION rider_location_partitions_ensure(p_months_ahead int) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    m timestamp;  -- a UTC month start WITHOUT a zone: month arithmetic never depends on the session's TimeZone
    child text;
    made int := 0;
BEGIN
    FOR i IN -1..p_months_ahead LOOP
        m := date_trunc('month', now() AT TIME ZONE 'UTC') + make_interval(months => i);
        child := 'rider_locations_' || to_char(m, '"y"YYYY"m"MM');
        IF to_regclass(child) IS NULL THEN
            EXECUTE format('CREATE TABLE %I (LIKE rider_locations INCLUDING DEFAULTS INCLUDING CONSTRAINTS)', child);
            EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (recorded_at >= %L AND recorded_at < %L)',
                           child, child || '_bounds',
                           m AT TIME ZONE 'UTC', (m + interval '1 month') AT TIME ZONE 'UTC');
            EXECUTE format('ALTER TABLE rider_locations ATTACH PARTITION %I FOR VALUES FROM (%L) TO (%L)',
                           child, m AT TIME ZONE 'UTC', (m + interval '1 month') AT TIME ZONE 'UTC');
            EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', child, child || '_bounds');
            made := made + 1;
        END IF;
    END LOOP;
    RETURN made;
END $$
"""

DROP_OLD = """
CREATE FUNCTION rider_location_partitions_drop(p_keep_days int) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    child text;
    month_start timestamp;  -- UTC, no zone (see ensure)
    dropped int := 0;
BEGIN
    FOR child IN
        SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'rider_locations'::regclass AND c.relname ~ '^rider_locations_y[0-9]{4}m[0-9]{2}$'
        ORDER BY c.relname
    LOOP
        month_start := make_timestamp(substr(child, 18, 4)::int, substr(child, 23, 2)::int, 1, 0, 0, 0);
        IF (month_start + interval '1 month') AT TIME ZONE 'UTC' <= now() - make_interval(days => p_keep_days) THEN
            EXECUTE format('ALTER TABLE rider_locations DETACH PARTITION %I', child);
            EXECUTE format('DROP TABLE %I', child);
            dropped := dropped + 1;
        END IF;
    END LOOP;
    RETURN dropped;
END $$
"""


def upgrade() -> None:
    op.create_table(
        "rider_locations",
        sa.Column("rider_id", sa.Uuid(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "location",
            geoalchemy2.types.Geography(
                geometry_type="POINT",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
            ),
            nullable=False,
        ),
        sa.Column("accuracy_m", sa.SmallInteger(), nullable=True),
        sa.Column("speed_kmh", sa.SmallInteger(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "accuracy_m IS NULL OR accuracy_m BETWEEN 0 AND 10000", name=op.f("ck_rider_locations_accuracy_range")
        ),
        sa.CheckConstraint(
            "speed_kmh IS NULL OR speed_kmh BETWEEN 0 AND 300", name=op.f("ck_rider_locations_speed_range")
        ),
        sa.ForeignKeyConstraint(["rider_id"], ["riders.id"], name=op.f("fk_rider_locations_rider_id_riders")),
        sa.PrimaryKeyConstraint("rider_id", "recorded_at", name=op.f("pk_rider_locations")),
        postgresql_partition_by="RANGE (recorded_at)",
    )
    op.create_index(
        "ix_rider_locations_recorded_brin",
        "rider_locations",
        ["recorded_at"],
        postgresql_using="brin",
        postgresql_with={"autosummarize": "on"},
    )
    op.execute(ENSURE)
    op.execute(DROP_OLD)
    # The app role is DML-only (docker/postgres/init): it runs these two functions as their OWNER (SECURITY DEFINER,
    # search_path pinned against hijacking), nothing else. Found by the test of the scheduled job (must be owner).
    for fn in ("rider_location_partitions_ensure(int)", "rider_location_partitions_drop(int)"):
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        when_app_role_exists = (
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'food_app') THEN {} END IF; END $$"
        )
        op.execute(when_app_role_exists.format(f"GRANT EXECUTE ON FUNCTION {fn} TO food_app;"))  # constants only
    op.execute("SELECT rider_location_partitions_ensure(2)")  # previous, current and the next 2 months


def downgrade() -> None:
    op.execute("DROP FUNCTION rider_location_partitions_drop(int)")
    op.execute("DROP FUNCTION rider_location_partitions_ensure(int)")
    op.drop_table("rider_locations")  # with every partition
