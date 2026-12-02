"""kitchen station capacity 7b

PURPOSE:    Phase 7b: kitchen_stations.capacity (tickets cooked at once; NULL = unlimited) + CHECK capacity > 0.
            The column is nullable without a default (metadata-only); the CHECK is added NOT VALID and VALIDATED in its
            own autocommit transaction (alembic/README.md), even though the table is small.
LAYER:      migrations
Revision:   0029  (down: 0028)
Created:    2026-10-26
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0029"
down_revision: str | Sequence[str] | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("kitchen_stations", sa.Column("capacity", sa.SmallInteger(), nullable=True))
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE kitchen_stations ADD CONSTRAINT ck_kitchen_stations_capacity_positive"
        " CHECK (capacity IS NULL OR capacity > 0) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE kitchen_stations VALIDATE CONSTRAINT ck_kitchen_stations_capacity_positive")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE kitchen_stations DROP CONSTRAINT ck_kitchen_stations_capacity_positive")
    op.drop_column("kitchen_stations", "capacity")
