"""orders outlet queue indexes 7a

PURPOSE:    Phase 7a: two partial indexes on orders, built CONCURRENTLY on an existing table, alone in their
            revision (alembic/README.md):
            - ix_orders_outlet_open (outlet_id, status, placed_at) WHERE status is open: an outlet's live queue
              (GET /outlets/{id}/orders?status=..., oldest first).
            - ix_orders_pending_since (pending_at) WHERE status = 'PENDING': the auto-reject job's cutoff scan.
LAYER:      migrations
Revision:   0028  (down: 0027)
Created:    2026-10-26
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0028"
down_revision: str | Sequence[str] | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPEN = "status IN ('CONFIRMED', 'FAILED_DELIVERY', 'OUT_FOR_DELIVERY', 'PENDING', 'PREPARING', 'READY')"


def upgrade() -> None:
    create_index_concurrently("ix_orders_outlet_open", "orders", ["outlet_id", "status", "placed_at"], where=OPEN)
    create_index_concurrently("ix_orders_pending_since", "orders", ["pending_at"], where="status = 'PENDING'")


def downgrade() -> None:
    drop_index_concurrently("ix_orders_pending_since")
    drop_index_concurrently("ix_orders_outlet_open")
