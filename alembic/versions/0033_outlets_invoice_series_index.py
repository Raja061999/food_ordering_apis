"""outlets invoice series index 7c 2

PURPOSE:    Phase 7c-2: uq_outlets_invoice_series (invoice_series): an invoice series belongs to one outlet (deleted
            ones too: their invoices keep the numbers), so invoice numbers are unique per GSTIN per financial year.
            Built CONCURRENTLY on an existing table, alone in its revision.
LAYER:      migrations
Revision:   0033  (down: 0032)
Created:    2026-10-28
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0033"
down_revision: str | Sequence[str] | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_index_concurrently("uq_outlets_invoice_series", "outlets", ["invoice_series"], unique=True)


def downgrade() -> None:
    drop_index_concurrently("uq_outlets_invoice_series")
