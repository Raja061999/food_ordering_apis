"""pos bills shifts 7c

PURPOSE:    Phase 7c-1: the POS (ADR 0031).
            - New tables (plain indexes): pos_shifts (+ partial UNIQUE: one OPEN shift per cashier per outlet),
              pos_cash_movements, pos_bills (+ partial index on live bills), pos_bill_lines.
            - orders: a counter sale has no customer / address / saga / payment method yet: those five columns DROP NOT
              NULL (metadata-only), guarded by CHECK online_fields per channel; new fulfilment (constant default:
              metadata-only), table_no, pos_bill_id; CHECKs fulfilment + pos_fields.
            - command_log: the kind CHECK gains the POS commands (swap).
            - Every CHECK on an existing table: NOT VALID, then VALIDATED in its own autocommit transaction.
            - uq_orders_pos_bill is built CONCURRENTLY in 0031.
LAYER:      migrations
Revision:   0030  (down: 0029)
Created:    2026-10-27

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0030"
down_revision: str | Sequence[str] | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KITCHEN_KINDS = ("ASSIGN_CHEF", "REVOKE_CHEF")
POS_KINDS = ("ADD_ITEM", "REMOVE_ITEM", "CHANGE_QTY", "APPLY_DISCOUNT", "HOLD_BILL", "RESUME_BILL", "VOID_BILL")
CHECKS = (
    ("orders", "ck_orders_fulfilment", "fulfilment IN ('DELIVERY', 'TAKEAWAY', 'DINE_IN')"),
    (
        "orders",
        "ck_orders_online_fields",
        "channel <> 'ONLINE' OR (customer_id IS NOT NULL AND address IS NOT NULL AND delivery_location IS NOT NULL"
        " AND checkout_saga_id IS NOT NULL AND payment_method IS NOT NULL AND fulfilment = 'DELIVERY')",
    ),
    (
        "orders",
        "ck_orders_pos_fields",
        "channel <> 'POS' OR (pos_bill_id IS NOT NULL AND fulfilment IN ('TAKEAWAY', 'DINE_IN'))",
    ),
)


def _kinds(kinds: tuple[str, ...]) -> None:
    values = "', '".join(kinds)
    op.execute("ALTER TABLE command_log DROP CONSTRAINT ck_command_log_kind")
    op.execute(f"ALTER TABLE command_log ADD CONSTRAINT ck_command_log_kind CHECK (kind IN ('{values}')) NOT VALID")


def upgrade() -> None:
    op.create_table(
        "pos_shifts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("cashier_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("opening_float_paise", sa.Integer(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("(status = 'CLOSED') = (closed_at IS NOT NULL)", name=op.f("ck_pos_shifts_closed_data")),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name=op.f("ck_pos_shifts_status")),
        sa.CheckConstraint("opening_float_paise >= 0", name=op.f("ck_pos_shifts_float_not_negative")),
        sa.ForeignKeyConstraint(["cashier_id"], ["admin_users.id"], name=op.f("fk_pos_shifts_cashier_id_admin_users")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_pos_shifts_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pos_shifts")),
    )
    op.create_index(
        "ix_pos_shifts_outlet", "pos_shifts", ["outlet_id", sa.literal_column("opened_at DESC")], unique=False
    )
    op.create_index(
        "uq_pos_shifts_open",
        "pos_shifts",
        ["outlet_id", "cashier_id"],
        unique=True,
        postgresql_where=sa.text("status = 'OPEN'"),
    )
    op.create_table(
        "pos_cash_movements",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("kind IN ('CASH_IN', 'CASH_OUT')", name=op.f("ck_pos_cash_movements_kind")),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_pos_cash_movements_amount_positive")),
        sa.ForeignKeyConstraint(
            ["shift_id"], ["pos_shifts.id"], name=op.f("fk_pos_cash_movements_shift_id_pos_shifts")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pos_cash_movements")),
    )
    op.create_index("ix_pos_cash_movements_shift", "pos_cash_movements", ["shift_id", "created_at"], unique=False)
    op.create_table(
        "pos_bills",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("opened_by", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("fulfilment", sa.String(length=10), nullable=False),
        sa.Column("table_no", sa.String(length=10), nullable=True),
        sa.Column("customer_name", sa.String(length=60), nullable=True),
        sa.Column("discount_bps", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("discount_by", sa.Uuid(), nullable=True),
        sa.Column("next_line_no", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("held_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("void_reason", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("(status = 'SENT') <= (order_id IS NOT NULL)", name=op.f("ck_pos_bills_sent_has_order")),
        sa.CheckConstraint(
            "(status = 'VOID') = (voided_at IS NOT NULL AND void_reason IS NOT NULL)",
            name=op.f("ck_pos_bills_void_data"),
        ),
        sa.CheckConstraint("fulfilment <> 'DINE_IN' OR table_no IS NOT NULL", name=op.f("ck_pos_bills_dine_in_table")),
        sa.CheckConstraint("fulfilment IN ('DINE_IN', 'TAKEAWAY')", name=op.f("ck_pos_bills_fulfilment")),
        sa.CheckConstraint("status IN ('OPEN', 'HELD', 'SENT', 'VOID')", name=op.f("ck_pos_bills_status")),
        sa.CheckConstraint("discount_bps BETWEEN 0 AND 10000", name=op.f("ck_pos_bills_discount_range")),
        sa.ForeignKeyConstraint(["opened_by"], ["admin_users.id"], name=op.f("fk_pos_bills_opened_by_admin_users")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_pos_bills_order_id_orders")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_pos_bills_outlet_id_outlets")),
        sa.ForeignKeyConstraint(["shift_id"], ["pos_shifts.id"], name=op.f("fk_pos_bills_shift_id_pos_shifts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pos_bills")),
    )
    op.create_index(
        "ix_pos_bills_outlet_live",
        "pos_bills",
        ["outlet_id", "status", "created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('HELD', 'OPEN')"),
    )
    op.create_index("ix_pos_bills_shift", "pos_bills", ["shift_id"], unique=False)
    op.create_table(
        "pos_bill_lines",
        sa.Column("bill_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.SmallInteger(), nullable=False),
        sa.Column("variant_id", sa.Uuid(), nullable=False),
        sa.Column("qty", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("qty > 0", name=op.f("ck_pos_bill_lines_qty_positive")),
        sa.ForeignKeyConstraint(
            ["bill_id"], ["pos_bills.id"], name=op.f("fk_pos_bill_lines_bill_id_pos_bills"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["variant_id"], ["product_variants.id"], name=op.f("fk_pos_bill_lines_variant_id_product_variants")
        ),
        sa.PrimaryKeyConstraint("bill_id", "line_no", name=op.f("pk_pos_bill_lines")),
    )
    op.add_column("orders", sa.Column("fulfilment", sa.String(length=10), server_default="DELIVERY", nullable=False))
    op.add_column("orders", sa.Column("table_no", sa.String(length=10), nullable=True))
    op.add_column("orders", sa.Column("pos_bill_id", sa.Uuid(), nullable=True))
    op.alter_column("orders", "customer_id", existing_type=sa.UUID(), nullable=True)
    op.alter_column("orders", "checkout_saga_id", existing_type=sa.UUID(), nullable=True)
    op.alter_column("orders", "payment_method", existing_type=sa.VARCHAR(length=8), nullable=True)
    op.alter_column("orders", "address", existing_type=postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    op.alter_column(
        "orders",
        "delivery_location",
        existing_type=geoalchemy2.types.Geography(
            geometry_type="POINT",
            srid=4326,
            dimension=2,
            spatial_index=False,
            from_text="ST_GeogFromText",
            name="geography",
            nullable=False,
            _spatial_index_reflected=True,
        ),
        nullable=True,
    )

    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, name, expr in CHECKS:
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
    _kinds(KITCHEN_KINDS + POS_KINDS)
    with op.get_context().autocommit_block():
        for table, name, _ in CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")
        op.execute("ALTER TABLE command_log VALIDATE CONSTRAINT ck_command_log_kind")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # rows only 7c can produce cannot satisfy the 7b schema: drop them (dev / test only: before any deployment)
    op.execute("DELETE FROM command_log WHERE kind IN ('" + "', '".join(POS_KINDS) + "')")  # noqa: S608 - constants
    op.execute(
        "DELETE FROM kot_items WHERE kot_id IN (SELECT k.id FROM kots k JOIN orders o ON o.id = k.order_id"
        " WHERE o.channel = 'POS')"
    )
    op.execute("DELETE FROM kots WHERE order_id IN (SELECT id FROM orders WHERE channel = 'POS')")
    op.execute("UPDATE pos_bills SET order_id = NULL")
    op.execute("DELETE FROM orders WHERE channel = 'POS'")
    for table, name, _ in CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    _kinds(KITCHEN_KINDS)
    op.alter_column(
        "orders",
        "delivery_location",
        existing_type=geoalchemy2.types.Geography(
            geometry_type="POINT",
            srid=4326,
            dimension=2,
            spatial_index=False,
            from_text="ST_GeogFromText",
            name="geography",
            nullable=False,
            _spatial_index_reflected=True,
        ),
        nullable=False,
    )
    op.alter_column("orders", "address", existing_type=postgresql.JSONB(astext_type=sa.Text()), nullable=False)
    op.alter_column("orders", "payment_method", existing_type=sa.VARCHAR(length=8), nullable=False)
    op.alter_column("orders", "checkout_saga_id", existing_type=sa.UUID(), nullable=False)
    op.alter_column("orders", "customer_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("orders", "pos_bill_id")
    op.drop_column("orders", "table_no")
    op.drop_column("orders", "fulfilment")
    op.drop_table("pos_bill_lines")
    op.drop_index("ix_pos_bills_shift", table_name="pos_bills")
    op.drop_index(
        "ix_pos_bills_outlet_live", table_name="pos_bills", postgresql_where=sa.text("status IN ('HELD', 'OPEN')")
    )
    op.drop_table("pos_bills")
    op.drop_index("ix_pos_cash_movements_shift", table_name="pos_cash_movements")
    op.drop_table("pos_cash_movements")
    op.drop_index("uq_pos_shifts_open", table_name="pos_shifts", postgresql_where=sa.text("status = 'OPEN'"))
    op.drop_index("ix_pos_shifts_outlet", table_name="pos_shifts")
    op.drop_table("pos_shifts")
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE command_log VALIDATE CONSTRAINT ck_command_log_kind")
