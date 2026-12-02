"""payment intents top-up index 6b

PURPOSE:    Phase 6b: partial UNIQUE index uq_payment_intents_topup (wallet_topup_id) WHERE wallet_topup_id IS NOT NULL:
            one intent per top-up (idempotent create) and the lookup of a top-up's intent. Built CONCURRENTLY on an
            existing table, alone in its revision (alembic/README.md).
LAYER:      migrations
Revision:   0026  (down: 0025)
Created:    2026-10-26
"""

from collections.abc import Sequence

from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0026"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    create_index_concurrently(
        "uq_payment_intents_topup",
        "payment_intents",
        ["wallet_topup_id"],
        unique=True,
        where="wallet_topup_id IS NOT NULL",
    )


def downgrade() -> None:
    drop_index_concurrently("uq_payment_intents_topup")
