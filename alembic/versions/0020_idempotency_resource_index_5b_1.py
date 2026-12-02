"""idempotency keys by resource 5b-1

PURPOSE:    UNIQUE (resource_id) on idempotency_keys: every checkout reads its key BY SAGA (the final answer read in
            CheckoutFacade and the saga's last step, IdempotencyStore.complete). Without it each checkout seq-scans a
            day of keys (found while writing the 5b-1 INDEXES section). UNIQUE: one key per saga (the key and the saga
            are inserted in one transaction). Built CONCURRENTLY: no write lock on a live table.
LAYER:      migrations
Revision:   0020  (down: 0019)
Created:    2026-10-23

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_index_concurrently("uq_idempotency_keys_resource", "idempotency_keys", ["resource_id"], unique=True)


def downgrade() -> None:
    drop_index_concurrently("uq_idempotency_keys_resource")
