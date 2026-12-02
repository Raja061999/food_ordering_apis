"""orders refund-due index 5c

PURPOSE:    Phase 5c: partial index ix_orders_refund_due (updated_at, id) WHERE refund_due_paise > 0, Phase 6's refund
            queue (oldest first). Built CONCURRENTLY on an existing table, alone in its revision (alembic/README.md):
            only orders that owe money back are in it, so it stays tiny however many orders exist. EXPLAIN:
            docs/explain/phase5c_orders.md.
LAYER:      migrations
Revision:   0023  (down: 0022)
Created:    2026-10-25
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_index_concurrently("ix_orders_refund_due", "orders", ["updated_at", "id"], where="refund_due_paise > 0")


def downgrade() -> None:
    drop_index_concurrently("ix_orders_refund_due")
