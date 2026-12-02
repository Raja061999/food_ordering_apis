"""customer erasure 5a-1

PURPOSE:    Account deletion erases identity in the same transaction (5a-1 amendment):
            - customers.phone becomes nullable (a deleted account is scrubbed: phone / email NULL, name "Deleted user"),
              guarded by CHECK phone_present (phone IS NOT NULL OR deleted_at IS NOT NULL), added NOT VALID then
              VALIDATED without the exclusive lock.
            - customers.linked_customer_ids uuid[] (constant default: metadata-only): deleted accounts this identity
              belonged to (found through the tombstones), counted by per-user coupon limits and the first-order rule.
            DROP NOT NULL is metadata-only. No index: linked ids are read with the customer row (PK).
LAYER:      migrations
Revision:   0018  (down: 0017)
Created:    2026-10-20

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "customers",
        sa.Column(
            "linked_customer_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
    )
    op.alter_column("customers", "phone", existing_type=sa.String(length=16), nullable=True)
    op.execute(
        "ALTER TABLE customers ADD CONSTRAINT ck_customers_phone_present"
        " CHECK (phone IS NOT NULL OR deleted_at IS NOT NULL) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE customers VALIDATE CONSTRAINT ck_customers_phone_present")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE customers DROP CONSTRAINT ck_customers_phone_present")
    # scrubbed (deleted) accounts have no phone: give them an unusable placeholder so NOT NULL can come back
    op.execute("UPDATE customers SET phone = '+0' || substr(replace(id::text, '-', ''), 1, 14) WHERE phone IS NULL")
    op.alter_column("customers", "phone", existing_type=sa.String(length=16), nullable=False)
    op.drop_column("customers", "linked_customer_ids")
