"""orders pos bill index 7c

PURPOSE:    Phase 7c-1: uq_orders_pos_bill (pos_bill_id) WHERE pos_bill_id IS NOT NULL: one order per POS bill (sending
            a bill twice cannot create a second order). Built CONCURRENTLY on an existing table, alone in its revision.
LAYER:      migrations
Revision:   0031  (down: 0030)
Created:    2026-10-27
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0031"
down_revision: str | Sequence[str] | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_index_concurrently(
        "uq_orders_pos_bill", "orders", ["pos_bill_id"], unique=True, where="pos_bill_id IS NOT NULL"
    )


def downgrade() -> None:
    drop_index_concurrently("uq_orders_pos_bill")
