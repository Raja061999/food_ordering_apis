"""Outlets (PostGIS): outlets, outlet_timings, outlet_holidays, delivery_zones + outlet FKs on RBAC tables.

PURPOSE:    Phase 3a. Locations as geography(Point/Polygon, 4326) for nearby search and zone containment.
LAYER:      migrations
Revision:   0008  (down: 0007)

Indexes (new tables, plain CREATE INDEX):
  uq_outlets_code                  outlet by code (admin)                          WHERE deleted_at IS NULL
  ix_outlets_location_active GiST  nearby outlets: ST_DWithin + KNN `<->`
                                   WHERE status='ACTIVE' AND deleted_at IS NULL
  uq_outlet_timings_window         no duplicate window; timings of an outlet (FK)
  uq_outlet_holidays_day           "is today a holiday"; FK
  ix_delivery_zones_area_active GiST  serviceability: zones covering a point     WHERE is_active
  ix_delivery_zones_outlet_id      zones of an outlet; FK

Safe FK on EXISTING tables (user_roles.outlet_id, user_permission_overrides.outlet_id):
  1. abort with a clear message if any row references an outlet that does not exist (no silent data loss)
  2. ADD CONSTRAINT ... NOT VALID: brief lock, existing rows not scanned, new writes checked immediately
  3. VALIDATE CONSTRAINT: full scan under SHARE UPDATE EXCLUSIVE (reads and writes continue)
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from geoalchemy2 import Geography

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)
FK_TARGETS = (
    ("user_roles", "fk_user_roles_outlet_id_outlets"),
    ("user_permission_overrides", "fk_user_permission_overrides_outlet_id_outlets"),
)


def _audit_columns() -> list[sa.Column[Any]]:
    return [
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "outlets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("address_line", sa.Text(), nullable=False),
        sa.Column("city", sa.String(80), nullable=False),
        sa.Column("state_code", sa.String(2), nullable=False),
        sa.Column("pincode", sa.String(6), nullable=False),
        sa.Column("location", Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("fssai_number", sa.String(14), nullable=False),
        sa.Column("gstin", sa.String(15), nullable=False),
        sa.Column("is_open", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("auto_accept", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("deleted_at", TS, nullable=True),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_outlets"),
        sa.CheckConstraint("status IN ('DRAFT', 'ACTIVE', 'SUSPENDED')", name="status"),
        sa.CheckConstraint("fssai_number ~ '^[0-9]{14}$'", name="fssai_format"),
        sa.CheckConstraint("gstin ~ '^[0-9]{2}[A-Z0-9]{13}$'", name="gstin_format"),
    )
    op.create_index("uq_outlets_code", "outlets", ["code"], unique=True, postgresql_where=sa.text("deleted_at IS NULL"))
    op.create_index(
        "ix_outlets_location_active",
        "outlets",
        ["location"],
        postgresql_using="gist",
        postgresql_where=sa.text("status = 'ACTIVE' AND deleted_at IS NULL"),
    )
    op.create_table(
        "outlet_timings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("opens_at", sa.Time(), nullable=False),
        sa.Column("closes_at", sa.Time(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_outlet_timings"),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["outlets.id"], name="fk_outlet_timings_outlet_id_outlets", ondelete="CASCADE"
        ),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        sa.CheckConstraint("opens_at <> closes_at", name="non_empty"),
    )
    op.create_index("uq_outlet_timings_window", "outlet_timings", ["outlet_id", "weekday", "opens_at"], unique=True)
    op.create_table(
        "outlet_holidays",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_outlet_holidays"),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["outlets.id"], name="fk_outlet_holidays_outlet_id_outlets", ondelete="CASCADE"
        ),
    )
    op.create_index("uq_outlet_holidays_day", "outlet_holidays", ["outlet_id", "day"], unique=True)
    op.create_table(
        "delivery_zones",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("area", Geography(geometry_type="POLYGON", srid=4326, spatial_index=False), nullable=False),
        sa.Column("fee_paise", sa.Integer(), nullable=False),
        sa.Column("min_order_paise", sa.Integer(), nullable=False),
        sa.Column("eta_minutes", sa.SmallInteger(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        *_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="pk_delivery_zones"),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["outlets.id"], name="fk_delivery_zones_outlet_id_outlets", ondelete="CASCADE"
        ),
        sa.CheckConstraint("fee_paise >= 0 AND min_order_paise >= 0", name="money_non_negative"),
        sa.CheckConstraint("eta_minutes BETWEEN 1 AND 300", name="eta"),
    )
    op.create_index(
        "ix_delivery_zones_area_active",
        "delivery_zones",
        ["area"],
        postgresql_using="gist",
        postgresql_where=sa.text("is_active"),
    )
    op.create_index("ix_delivery_zones_outlet_id", "delivery_zones", ["outlet_id"])

    # Safe FKs on existing RBAC tables (see module docstring).
    conn = op.get_bind()
    for table, fk_name in FK_TARGETS:
        orphans = conn.execute(
            sa.text(
                f"SELECT count(*) FROM {table} t WHERE t.outlet_id IS NOT NULL "  # noqa: S608 - fixed table names
                "AND NOT EXISTS (SELECT 1 FROM outlets o WHERE o.id = t.outlet_id)"
            )
        ).scalar_one()
        if orphans:
            raise RuntimeError(
                f"{orphans} row(s) in {table} reference outlets that do not exist. Create those outlets or delete "  # noqa: S608
                f"the rows (SELECT * FROM {table} WHERE outlet_id IS NOT NULL), then re-run the migration."
            )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {fk_name} FOREIGN KEY (outlet_id) "
            "REFERENCES outlets (id) ON DELETE RESTRICT NOT VALID"
        )
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {fk_name}")


def downgrade() -> None:
    for table, fk_name in FK_TARGETS:
        op.drop_constraint(op.f(fk_name), table, type_="foreignkey")
    op.drop_table("delivery_zones")
    op.drop_table("outlet_holidays")
    op.drop_table("outlet_timings")
    op.drop_table("outlets")
