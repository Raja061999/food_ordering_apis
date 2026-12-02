"""order modify / cancel 5c

PURPOSE:    Phase 5c: modify while PENDING (price lock, revisions), cancel, derived refund due, order idempotency.
            - orders: pending_at (the modify window starts here; backfilled = placed_at), captured_paise (ONLINE: the
              captured amount; backfilled = payable for captured ONLINE orders), refunds_issued_paise (Phase 6),
              refund_due_paise (DERIVED: max(captured - payable, 0) - refunds issued), modification_count,
              cancelled_at / cancel_reason, and the zone that priced the delivery fee (delivery_zone_id,
              zone_fee_paise, zone_min_order_paise; pre-5c orders: fee backfilled from the breakdown, zone unknown).
              All added with constant defaults (metadata-only in PG 11+). CHECK refund_bounds is added NOT VALID and
              VALIDATED in its own autocommit transaction (no scan under the exclusive lock).
            - order_revisions: the order BEFORE each modification (Memento, ADR 0025). New table: plain indexes.
            - idempotency_keys: scope CHECK gains 'order' (swapped NOT VALID, then VALIDATED).
            The refund-due partial index is built CONCURRENTLY in 0023 (a concurrent build gets its own revision).
LAYER:      migrations
Revision:   0022  (down: 0021)
Created:    2026-10-25

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS): 0023
  - NOT NULL column on a big table -> constant default (no rewrite), backfill, CHECK NOT VALID + VALIDATE
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REFUND_BOUNDS = (
    "captured_paise >= 0 AND refunds_issued_paise >= 0 AND refund_due_paise >= 0"
    " AND refund_due_paise + refunds_issued_paise <= captured_paise"
)


def _scope_check(values: tuple[str, ...]) -> None:
    op.execute("ALTER TABLE idempotency_keys DROP CONSTRAINT ck_idempotency_keys_scope")
    listed = ", ".join(f"'{v}'" for v in values)
    op.execute(
        f"ALTER TABLE idempotency_keys ADD CONSTRAINT ck_idempotency_keys_scope CHECK (scope IN ({listed})) NOT VALID"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # ---- orders: constant defaults only (no table rewrite), then backfill
    op.add_column(
        "orders", sa.Column("pending_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)
    )
    op.add_column("orders", sa.Column("captured_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("orders", sa.Column("refunds_issued_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("orders", sa.Column("refund_due_paise", sa.Integer(), server_default="0", nullable=False))
    op.add_column("orders", sa.Column("modification_count", sa.SmallInteger(), server_default="0", nullable=False))
    op.add_column("orders", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("cancel_reason", sa.String(length=32), nullable=True))
    op.add_column("orders", sa.Column("delivery_zone_id", sa.Uuid(), nullable=True))
    op.add_column("orders", sa.Column("zone_fee_paise", sa.Integer(), nullable=True))
    op.add_column("orders", sa.Column("zone_min_order_paise", sa.Integer(), nullable=True))
    # pre-5c orders: the window starts at placement; ONLINE orders exist only once captured (ADR 0022)
    op.execute(
        "UPDATE orders SET pending_at = placed_at,"
        " captured_paise = CASE WHEN payment_method = 'ONLINE' AND payment_status = 'CAPTURED'"
        " THEN payable_paise ELSE 0 END,"
        " zone_fee_paise = (SELECT (f ->> 'gross_paise')::int FROM jsonb_array_elements(breakdown -> 'fees') f"
        " WHERE f ->> 'kind' = 'DELIVERY' LIMIT 1)"
    )
    op.execute(f"ALTER TABLE orders ADD CONSTRAINT ck_orders_refund_bounds CHECK ({REFUND_BOUNDS}) NOT VALID")
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT ck_orders_modification_count CHECK (modification_count >= 0) NOT VALID"
    )
    _scope_check(("checkout", "order"))

    # ---- order_revisions (new table: plain indexes)
    op.create_table(
        "order_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("revision_no", sa.SmallInteger(), nullable=False),
        sa.Column("order_version", sa.Integer(), nullable=False),
        sa.Column("actor_type", sa.String(length=12), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("items", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("totals", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("breakdown", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pricing_hash", sa.String(length=64), nullable=False),
        sa.Column("address", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "delivery_location",
            geoalchemy2.types.Geography(
                geometry_type="POINT", srid=4326, spatial_index=False, from_text="ST_GeogFromText", name="geography"
            ),
            nullable=False,
        ),
        sa.Column("place_of_supply_state", sa.String(length=2), nullable=False),
        sa.Column("coupon_id", sa.Uuid(), nullable=True),
        sa.Column("coupon_code", sa.String(length=32), nullable=True),
        sa.Column("coupon_item_discount_paise", sa.Integer(), nullable=False),
        sa.Column("coupon_delivery_discount_paise", sa.Integer(), nullable=False),
        sa.Column("payable_paise", sa.Integer(), nullable=False),
        sa.Column("refund_due_paise", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("revision_no > 0", name=op.f("ck_order_revisions_revision_no_positive")),
        sa.ForeignKeyConstraint(
            ["order_id"], ["orders.id"], name=op.f("fk_order_revisions_order_id_orders"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_revisions")),
    )
    op.create_index("uq_order_revisions_order_no", "order_revisions", ["order_id", "revision_no"], unique=True)

    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE orders VALIDATE CONSTRAINT ck_orders_refund_bounds")
        op.execute("ALTER TABLE orders VALIDATE CONSTRAINT ck_orders_modification_count")
        op.execute("ALTER TABLE idempotency_keys VALIDATE CONSTRAINT ck_idempotency_keys_scope")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("uq_order_revisions_order_no", table_name="order_revisions")
    op.drop_table("order_revisions")
    # order-scope keys cannot exist under the 5b scope list; they are short-lived replays (24 h), drop them
    op.execute("DELETE FROM idempotency_keys WHERE scope = 'order'")
    _scope_check(("checkout",))
    op.execute("ALTER TABLE orders DROP CONSTRAINT ck_orders_modification_count")
    op.execute("ALTER TABLE orders DROP CONSTRAINT ck_orders_refund_bounds")
    for column in (
        "zone_min_order_paise",
        "zone_fee_paise",
        "delivery_zone_id",
        "cancel_reason",
        "cancelled_at",
        "modification_count",
        "refund_due_paise",
        "refunds_issued_paise",
        "captured_paise",
        "pending_at",
    ):
        op.drop_column("orders", column)
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE idempotency_keys VALIDATE CONSTRAINT ck_idempotency_keys_scope")
