"""Enable extensions: postgis, pg_trgm, pg_stat_statements.

PURPOSE:    Enable the PostgreSQL extensions the system depends on:
              postgis            delivery zones (polygon containment), nearest rider (ST_DWithin, KNN <->)
              pg_trgm            fuzzy product search fallback (GIN trigram indexes) when OpenSearch is down
              pg_stat_statements DB-level profiling (SPEC 2.4), read by /admin/debug/slow-queries
LAYER:      migrations
Revision:   0001  (down: none)

SAFETY: CREATE EXTENSION needs superuser (or rds_superuser on RDS) for postgis; this runs as the migrator role,
        never as the app role. pg_stat_statements additionally needs `shared_preload_libraries` (docker-compose.yml
        / RDS parameter group); creating the extension alone is not enough.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXTENSIONS = ("pg_stat_statements", "pg_trgm", "postgis")


def upgrade() -> None:
    for name in EXTENSIONS:
        op.execute(f'CREATE EXTENSION IF NOT EXISTS "{name}"')


def downgrade() -> None:
    # No CASCADE: if a later revision still uses an extension (e.g. a geography column), this fails loudly
    # instead of silently dropping data.
    for name in reversed(EXTENSIONS):
        op.execute(f'DROP EXTENSION IF EXISTS "{name}"')
