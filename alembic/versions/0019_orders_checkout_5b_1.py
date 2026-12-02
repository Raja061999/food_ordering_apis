"""orders checkout 5b-1

PURPOSE:    Phase 5b-1: checkout saga + placed orders. All NEW tables (no lock on existing ones; plain CREATE INDEX).
            - idempotency_keys: UNIQUE (customer_id, scope, key) = the lookup of every keyed request + the "one
              answer per key" rule; inserted in the SAME transaction as the saga it names.
            - checkout_sagas: saga_state. Partial (updated_at) WHERE state NOT IN (COMPLETED, FAILED) = the recovery
              job's work list (terminal rows never enter it); partial (cart_id) for the carts prune's SET NULL.
              CHECKs: state / failure enums; FAILED needs a failure and only COMPENSATING / FAILED carry one;
              ORDER_PLACED / COMPLETED <=> order_id.
            - orders: frozen snapshot (name, address, point, GSTIN, every amount, the breakdown JSON).
              UNIQUE checkout_saga_id and UNIQUE cart_id (one order per saga / cart: the DB half of "double submit ->
              one order"); (customer_id, placed_at DESC, id DESC) = "my orders" keyset; partial (customer_id) WHERE
              open = OrderPort.has_open_orders. CHECK money: payable = grand_total - wallet, all >= 0.
            - order_items: PK (order_id, line_no); CHECK gross = unit x qty, net = gross - discount.
            - order_status_log: (order_id, created_at) = an order's timeline (+ FK).
            Grants: default privileges (alembic/README.md) cover the new tables for food_app.
LAYER:      migrations
Revision:   0019  (down: 0018)
Created:    2026-10-23

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from geoalchemy2 import Geography
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("key", sa.String(length=80), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        sa.Column("response_status", sa.SmallInteger(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'COMPLETED') = (response_status IS NOT NULL)",
            name=op.f("ck_idempotency_keys_completed_has_response"),
        ),
        sa.CheckConstraint("scope IN ('checkout')", name=op.f("ck_idempotency_keys_scope")),
        sa.CheckConstraint("status IN ('IN_PROGRESS', 'COMPLETED')", name=op.f("ck_idempotency_keys_status")),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_idempotency_keys_customer_id_customers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_idempotency_keys")),
    )
    op.create_index(
        "uq_idempotency_keys_customer_scope_key", "idempotency_keys", ["customer_id", "scope", "key"], unique=True
    )
    op.create_table(
        "checkout_sagas",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("cart_id", sa.Uuid(), nullable=True),
        sa.Column("cart_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("failure", sa.String(length=24), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("payment_method", sa.String(length=8), nullable=False),
        sa.Column("coupon_id", sa.Uuid(), nullable=True),
        sa.Column("coupon_redemption_id", sa.Uuid(), nullable=True),
        sa.Column("stock_hold_id", sa.String(length=64), nullable=True),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pricing_hash", sa.String(length=64), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(state <> 'FAILED' OR failure IS NOT NULL) AND (failure IS NULL OR state IN ('COMPENSATING', 'FAILED'))",
            name=op.f("ck_checkout_sagas_failed_has_reason"),
        ),
        sa.CheckConstraint(
            "(state IN ('ORDER_PLACED', 'COMPLETED')) = (order_id IS NOT NULL)",
            name=op.f("ck_checkout_sagas_placed_has_order"),
        ),
        sa.CheckConstraint(
            "failure IS NULL OR failure IN ('COUPON_LIMIT_REACHED', 'COUPON_INVALID', 'COUPON_EXPIRED', "
            "'CART_CHANGED', 'OUT_OF_STOCK', 'DEADLINE_EXCEEDED')",
            name=op.f("ck_checkout_sagas_failure"),
        ),
        sa.CheckConstraint(
            "state IN ('PRICED', 'STOCK_RESERVED', 'COUPON_RESERVED', 'ORDER_PLACED', 'COMPLETED', "
            "'COMPENSATING', 'FAILED')",
            name=op.f("ck_checkout_sagas_state"),
        ),
        sa.ForeignKeyConstraint(
            ["cart_id"], ["carts.id"], name=op.f("fk_checkout_sagas_cart_id_carts"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"], name=op.f("fk_checkout_sagas_customer_id_customers")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_checkout_sagas")),
    )
    op.create_index("ix_checkout_sagas_customer", "checkout_sagas", ["customer_id"], unique=False)
    op.create_index(
        "ix_checkout_sagas_cart",
        "checkout_sagas",
        ["cart_id"],
        unique=False,
        postgresql_where=sa.text("cart_id IS NOT NULL"),
    )
    op.create_index(
        "ix_checkout_sagas_live",
        "checkout_sagas",
        ["updated_at"],
        unique=False,
        postgresql_where=sa.text("state NOT IN ('COMPLETED', 'FAILED')"),
    )
    op.create_table(
        "orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("cart_id", sa.Uuid(), nullable=True),
        sa.Column("checkout_saga_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("channel", sa.String(length=8), nullable=False),
        sa.Column("payment_method", sa.String(length=8), nullable=False),
        sa.Column("payment_status", sa.String(length=20), nullable=False),
        sa.Column("customer_name", sa.String(length=120), nullable=False),
        sa.Column("address", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "delivery_location", Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False
        ),
        sa.Column("outlet_gstin", sa.String(length=15), nullable=False),
        sa.Column("outlet_state", sa.String(length=2), nullable=False),
        sa.Column("place_of_supply_state", sa.String(length=2), nullable=False),
        sa.Column("supply_kind", sa.String(length=12), nullable=False),
        sa.Column("tax_mode", sa.String(length=10), nullable=False),
        sa.Column("items_subtotal_paise", sa.Integer(), nullable=False),
        sa.Column("item_discount_paise", sa.Integer(), nullable=False),
        sa.Column("packaging_fee_paise", sa.Integer(), nullable=False),
        sa.Column("delivery_fee_paise", sa.Integer(), nullable=False),
        sa.Column("delivery_discount_paise", sa.Integer(), nullable=False),
        sa.Column("taxable_paise", sa.Integer(), nullable=False),
        sa.Column("cgst_paise", sa.Integer(), nullable=False),
        sa.Column("sgst_paise", sa.Integer(), nullable=False),
        sa.Column("igst_paise", sa.Integer(), nullable=False),
        sa.Column("grand_total_paise", sa.Integer(), nullable=False),
        sa.Column("wallet_applied_paise", sa.Integer(), nullable=False),
        sa.Column("payable_paise", sa.Integer(), nullable=False),
        sa.Column("coupon_id", sa.Uuid(), nullable=True),
        sa.Column("coupon_code", sa.String(length=32), nullable=True),
        sa.Column("coupon_redemption_id", sa.Uuid(), nullable=True),
        sa.Column("rounding_strategy", sa.String(length=16), nullable=False),
        sa.Column("pricing_hash", sa.String(length=64), nullable=False),
        sa.Column("breakdown", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("placed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("event_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("channel IN ('ONLINE', 'POS')", name=op.f("ck_orders_channel")),
        sa.CheckConstraint(
            "payment_method IN ('COD', 'ONLINE', 'WALLET', 'CASH', 'CARD', 'UPI')",
            name=op.f("ck_orders_payment_method"),
        ),
        sa.CheckConstraint(
            "payment_status IN ('CREATED', 'PENDING', 'AUTHORIZED', 'CAPTURED', 'FAILED', 'VOIDED', "
            "'PARTIALLY_REFUNDED', 'REFUNDED')",
            name=op.f("ck_orders_payment_status"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CONFIRMED', 'PREPARING', 'READY', 'OUT_FOR_DELIVERY', 'DELIVERED', "
            "'CANCELLED', 'REJECTED', 'REFUNDED', 'FAILED_DELIVERY')",
            name=op.f("ck_orders_status"),
        ),
        sa.CheckConstraint(
            "items_subtotal_paise >= 0 AND item_discount_paise >= 0 AND packaging_fee_paise >= 0 AND "
            "delivery_fee_paise >= 0 AND delivery_discount_paise >= 0 AND taxable_paise >= 0 AND "
            "cgst_paise >= 0 AND sgst_paise >= 0 AND igst_paise >= 0 AND wallet_applied_paise >= 0 AND "
            "payable_paise = grand_total_paise - wallet_applied_paise AND payable_paise >= 0",
            name=op.f("ck_orders_money"),
        ),
        sa.ForeignKeyConstraint(["cart_id"], ["carts.id"], name=op.f("fk_orders_cart_id_carts"), ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["coupon_id"], ["coupons.id"], name=op.f("fk_orders_coupon_id_coupons")),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"], name=op.f("fk_orders_customer_id_customers")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_orders_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
    )
    op.create_index(
        "ix_orders_customer_open",
        "orders",
        ["customer_id"],
        unique=False,
        postgresql_where=sa.text(
            "status IN ('CONFIRMED', 'FAILED_DELIVERY', 'OUT_FOR_DELIVERY', 'PENDING', 'PREPARING', 'READY')"
        ),
    )
    op.create_index(
        "ix_orders_customer_placed",
        "orders",
        ["customer_id", sa.literal_column("placed_at DESC"), sa.literal_column("id DESC")],
        unique=False,
    )
    op.create_index(
        "uq_orders_cart", "orders", ["cart_id"], unique=True, postgresql_where=sa.text("cart_id IS NOT NULL")
    )
    op.create_index("uq_orders_checkout_saga", "orders", ["checkout_saga_id"], unique=True)
    op.create_table(
        "order_items",
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.SmallInteger(), nullable=False),
        sa.Column("variant_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("hsn", sa.String(length=8), nullable=False),
        sa.Column("qty", sa.SmallInteger(), nullable=False),
        sa.Column("unit_price_paise", sa.Integer(), nullable=False),
        sa.Column("gross_paise", sa.Integer(), nullable=False),
        sa.Column("discount_paise", sa.Integer(), nullable=False),
        sa.Column("net_paise", sa.Integer(), nullable=False),
        sa.Column("tax_rate_bps", sa.Integer(), nullable=False),
        sa.Column("taxable_paise", sa.Integer(), nullable=False),
        sa.Column("cgst_paise", sa.Integer(), nullable=False),
        sa.Column("sgst_paise", sa.Integer(), nullable=False),
        sa.Column("igst_paise", sa.Integer(), nullable=False),
        sa.Column("total_paise", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "gross_paise = unit_price_paise * qty AND net_paise = gross_paise - discount_paise AND discount_paise >= 0",
            name=op.f("ck_order_items_line_math"),
        ),
        sa.CheckConstraint("qty > 0", name=op.f("ck_order_items_qty_positive")),
        sa.ForeignKeyConstraint(
            ["order_id"], ["orders.id"], name=op.f("fk_order_items_order_id_orders"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("order_id", "line_no", name=op.f("pk_order_items")),
    )
    op.create_table(
        "order_status_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(length=20), nullable=True),
        sa.Column("to_status", sa.String(length=20), nullable=False),
        sa.Column("actor_type", sa.String(length=12), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"], ["orders.id"], name=op.f("fk_order_status_log_order_id_orders"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_status_log")),
    )
    op.create_index("ix_order_status_log_order", "order_status_log", ["order_id", "created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_order_status_log_order", table_name="order_status_log")
    op.drop_table("order_status_log")
    op.drop_table("order_items")
    op.drop_index("uq_orders_checkout_saga", table_name="orders")
    op.drop_index("uq_orders_cart", table_name="orders", postgresql_where=sa.text("cart_id IS NOT NULL"))
    op.drop_index("ix_orders_customer_placed", table_name="orders")
    op.drop_index(
        "ix_orders_customer_open",
        table_name="orders",
        postgresql_where=sa.text(
            "status IN ('CONFIRMED', 'FAILED_DELIVERY', 'OUT_FOR_DELIVERY', 'PENDING', 'PREPARING', 'READY')"
        ),
    )
    op.drop_table("orders")
    op.drop_index(
        "ix_checkout_sagas_live",
        table_name="checkout_sagas",
        postgresql_where=sa.text("state NOT IN ('COMPLETED', 'FAILED')"),
    )
    op.drop_index(
        "ix_checkout_sagas_cart", table_name="checkout_sagas", postgresql_where=sa.text("cart_id IS NOT NULL")
    )
    op.drop_index("ix_checkout_sagas_customer", table_name="checkout_sagas")
    op.drop_table("checkout_sagas")
    op.drop_index("uq_idempotency_keys_customer_scope_key", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
