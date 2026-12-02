"""expired stock is not usable (8c-2 Part 0)

PURPOSE:    Phase 8c-2 Part 0 (ADR 0037): ONE definition of "expired", in the database, used by deduction, the
            availability check, receiving, the expiry job and the valuation report:
            - outlet_local_date(outlet_id): today in the outlet's own time zone, from the DB clock (now(): the
              transaction's start, so one transaction sees one date);
            - inventory_batch_expired(expires_on, outlet_id): expires_on < the outlet's local date. Use-by is
              INCLUSIVE: a batch is usable through the whole of its use-by day and expired from the next local
              midnight. A batch without a use-by date never expires.
            Both are LANGUAGE sql STABLE (inlinable, no writes): no table, no lock, nothing to backfill.
LAYER:      migrations
Revision:   0038  (down: 0037)
Created:    2026-11-12

DOWNGRADE: drops both functions (no code at 0037 calls them).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str | Sequence[str] | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCAL_DATE_FN = """
CREATE FUNCTION outlet_local_date(p_outlet uuid) RETURNS date
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT (now() AT TIME ZONE o.timezone)::date FROM outlets o WHERE o.id = p_outlet
$$
"""

EXPIRED_FN = """
CREATE FUNCTION inventory_batch_expired(p_expires_on date, p_outlet uuid) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT p_expires_on IS NOT NULL AND p_expires_on < outlet_local_date(p_outlet)
$$
"""


def upgrade() -> None:
    op.execute(LOCAL_DATE_FN)
    op.execute(EXPIRED_FN)
    op.execute(
        "COMMENT ON FUNCTION inventory_batch_expired(date, uuid) IS"
        " 'Use-by is inclusive: expired from the local midnight AFTER expires_on (ADR 0037)'"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION inventory_batch_expired(date, uuid)")
    op.execute("DROP FUNCTION outlet_local_date(uuid)")
