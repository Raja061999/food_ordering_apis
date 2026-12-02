"""Price pg_trgm's similarity operator realistically so the planner uses the GIN trigram index.

PURPOSE:    Phase 3a. pg_trgm declares similarity_op (the `%` operator) with COST 1 (= a trivial operator). With 5k
            products (180 pages) the planner then prefers a Seq Scan that evaluates `%` on every row (~8 ms) over
            the GIN BitmapOr on ix_products_name_trgm (~0.25 ms). COST 20 reflects the real per-call work
            (trigram extraction + comparison); evidence in docs/INDEXES.md.
LAYER:      migrations
Revision:   0010  (down: 0009)

SAFETY: ALTER FUNCTION needs ownership of the extension's functions. Where the migrator is not the owner (some
        managed Postgres setups) this logs a WARNING instead of failing; search still works, only slower
        (FAILURE_MODES.md). NOTE: pg_dump does not dump changes to extension members: re-run this migration's
        upgrade (or the ALTER) after restoring a dump.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _set_cost(cost: int) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            ALTER FUNCTION similarity_op(text, text) COST {cost};
            ALTER FUNCTION similarity(text, text) COST {cost};
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING 'pg_trgm function cost not changed (not owner): trigram search may seq-scan';
        END $$;
        """
    )


def upgrade() -> None:
    _set_cost(20)


def downgrade() -> None:
    _set_cost(1)
