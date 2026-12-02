"""kitchen kot 7a

PURPOSE:    Phase 7a: the outlet order flow and the kitchen (ADR 0029).
            - New tables (plain indexes): kitchen_stations, chef_profiles, kots (+ partial index on OPEN tickets: the
              queue and the chef claim), kot_items, command_log (undoable kitchen commands).
            - categories / products: station_code (routing: product, else category, else MAIN), CHECK on its format.
            - orders: rejected_at / reject_reason (+ CHECK reject_data).
            - Every new column is nullable without a default (metadata-only); every CHECK on an existing table is added
              NOT VALID, then VALIDATED in its own autocommit transaction (no long lock).
            - The two new partial indexes on orders (outlet queue, auto-reject job) are built CONCURRENTLY in 0028.
LAYER:      migrations
Revision:   0027  (down: 0026)
Created:    2026-10-26  # 2026-10-26 09:06:11.589348+00:00

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0027"
down_revision: str | Sequence[str] | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATION = "station_code IS NULL OR station_code ~ '^[A-Z][A-Z0-9_]{1,15}$'"
CHECKS = (
    ("categories", "ck_categories_station_code", STATION),
    ("products", "ck_products_station_code", STATION),
    ("orders", "ck_orders_reject_data", "(rejected_at IS NULL) = (reject_reason IS NULL)"),
)


def upgrade() -> None:
    op.create_table(
        "chef_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("skills", postgresql.ARRAY(sa.String(length=16)), server_default="{}", nullable=False),
        sa.Column("on_shift", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.ForeignKeyConstraint(
            ["admin_user_id"], ["admin_users.id"], name=op.f("fk_chef_profiles_admin_user_id_admin_users")
        ),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_chef_profiles_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chef_profiles")),
    )
    op.create_index(
        "ix_chef_profiles_on_shift",
        "chef_profiles",
        ["outlet_id"],
        unique=False,
        postgresql_where=sa.text("on_shift AND is_active"),
    )
    op.create_index("uq_chef_profiles_user_outlet", "chef_profiles", ["admin_user_id", "outlet_id"], unique=True)
    op.create_table(
        "command_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("undoes_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("kind IN ('ASSIGN_CHEF', 'REVOKE_CHEF')", name=op.f("ck_command_log_kind")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_command_log_outlet_id_outlets")),
        sa.ForeignKeyConstraint(["undoes_id"], ["command_log.id"], name=op.f("fk_command_log_undoes_id_command_log")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_command_log")),
    )
    op.create_index(
        "ix_command_log_outlet", "command_log", ["outlet_id", sa.literal_column("created_at DESC")], unique=False
    )
    op.create_index("ix_command_log_target", "command_log", ["target_id"], unique=False)
    op.create_index(
        "uq_command_log_undoes",
        "command_log",
        ["undoes_id"],
        unique=True,
        postgresql_where=sa.text("undoes_id IS NOT NULL"),
    )
    op.create_table(
        "kitchen_stations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("code ~ '^[A-Z][A-Z0-9_]{1,15}$'", name=op.f("ck_kitchen_stations_code_format")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_kitchen_stations_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_kitchen_stations")),
    )
    op.create_index("uq_kitchen_stations_outlet_code", "kitchen_stations", ["outlet_id", "code"], unique=True)
    op.create_table(
        "kots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("station_code", sa.String(length=16), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("kot_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("priority", sa.SmallInteger(), nullable=False),
        sa.Column("chef_id", sa.Uuid(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("void_reason", sa.String(length=200), nullable=True),
        sa.Column("print_count", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint(
            "(status = 'VOID') = (voided_at IS NOT NULL AND void_reason IS NOT NULL)", name=op.f("ck_kots_void_data")
        ),
        sa.CheckConstraint("status <> 'DONE' OR done_at IS NOT NULL", name=op.f("ck_kots_done_data")),
        sa.CheckConstraint("status IN ('QUEUED', 'IN_PROGRESS', 'DONE', 'VOID')", name=op.f("ck_kots_status")),
        sa.CheckConstraint("kot_no > 0", name=op.f("ck_kots_kot_no_positive")),
        sa.CheckConstraint("print_count > 0", name=op.f("ck_kots_print_count_positive")),
        sa.CheckConstraint("priority BETWEEN 0 AND 2", name=op.f("ck_kots_priority")),
        sa.ForeignKeyConstraint(["chef_id"], ["chef_profiles.id"], name=op.f("fk_kots_chef_id_chef_profiles")),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], name=op.f("fk_kots_order_id_orders")),
        sa.ForeignKeyConstraint(["outlet_id"], ["outlets.id"], name=op.f("fk_kots_outlet_id_outlets")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_kots")),
    )
    op.create_index(
        "ix_kots_chef_open",
        "kots",
        ["chef_id"],
        unique=False,
        postgresql_where=sa.text("chef_id IS NOT NULL AND status IN ('IN_PROGRESS', 'QUEUED')"),
    )
    op.create_index(
        "ix_kots_open_queue",
        "kots",
        ["outlet_id", sa.literal_column("priority DESC"), "created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('IN_PROGRESS', 'QUEUED')"),
    )
    op.create_index("uq_kots_order_station", "kots", ["order_id", "station_code"], unique=True)
    op.create_index("uq_kots_outlet_day_no", "kots", ["outlet_id", "business_date", "kot_no"], unique=True)
    op.create_table(
        "kot_items",
        sa.Column("kot_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.SmallInteger(), nullable=False),
        sa.Column("variant_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("qty", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("qty > 0", name=op.f("ck_kot_items_qty_positive")),
        sa.ForeignKeyConstraint(["kot_id"], ["kots.id"], name=op.f("fk_kot_items_kot_id_kots"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("kot_id", "line_no", name=op.f("pk_kot_items")),
    )
    op.add_column("categories", sa.Column("station_code", sa.String(length=16), nullable=True))
    op.add_column("orders", sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("reject_reason", sa.String(length=32), nullable=True))
    op.add_column("products", sa.Column("station_code", sa.String(length=16), nullable=True))
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, name, expr in CHECKS:
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
    with op.get_context().autocommit_block():
        for table, name, _ in CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table, name, _ in CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    op.drop_column("products", "station_code")
    op.drop_column("orders", "reject_reason")
    op.drop_column("orders", "rejected_at")
    op.drop_column("categories", "station_code")
    op.drop_table("kot_items")
    op.drop_index("uq_kots_outlet_day_no", table_name="kots")
    op.drop_index("uq_kots_order_station", table_name="kots")
    op.drop_index(
        "ix_kots_open_queue", table_name="kots", postgresql_where=sa.text("status IN ('IN_PROGRESS', 'QUEUED')")
    )
    op.drop_index(
        "ix_kots_chef_open",
        table_name="kots",
        postgresql_where=sa.text("chef_id IS NOT NULL AND status IN ('IN_PROGRESS', 'QUEUED')"),
    )
    op.drop_table("kots")
    op.drop_index("uq_kitchen_stations_outlet_code", table_name="kitchen_stations")
    op.drop_table("kitchen_stations")
    op.drop_index("uq_command_log_undoes", table_name="command_log", postgresql_where=sa.text("undoes_id IS NOT NULL"))
    op.drop_index("ix_command_log_target", table_name="command_log")
    op.drop_index("ix_command_log_outlet", table_name="command_log")
    op.drop_table("command_log")
    op.drop_index("uq_chef_profiles_user_outlet", table_name="chef_profiles")
    op.drop_index(
        "ix_chef_profiles_on_shift", table_name="chef_profiles", postgresql_where=sa.text("on_shift AND is_active")
    )
    op.drop_table("chef_profiles")
