"""expiry alerts, par level, low-stock digests, valuation permission (8c-2)

PURPOSE:    Phase 8c-2 (ADR 0037):
            - inventory_items.expiry_warn_days (NULL = INVENTORY_EXPIRY_WARN_DAYS) + CHECK 0..365;
            - inventory_stock.par_level (NULL = the 8b-1 heuristic) + CHECK par_level >= reorder_level: added NOT
              VALID (brief lock, no scan), then VALIDATEd (reads / writes continue);
            - inventory_batches.expiry_alert_stage NOT NULL DEFAULT 'NONE' (a constant default: metadata only, no
              rewrite) + CHECK (NOT VALID, then VALIDATE) + trigger: the stage only moves forward, and a change of
              expires_on resets it to NONE (no code path edits expires_on; an ops correction must re-alert);
            - inventory_digest_runs (new table): the digest's dedupe key (outlet, local day, kind);
            - the permission inventory:valuation_read, granted to the SYSTEM roles ADMIN, ACCOUNTANT,
              INVENTORY_MANAGER, OUTLET_MANAGER (idempotent: ON CONFLICT DO NOTHING; a customised role keeps its
              other grants). The permission cache is bumped by scripts/seed_rbac.py and, as a backstop, by the
              startup fingerprint (the catalogue changed);
            - CONCURRENTLY, outside the transaction: ix_inventory_batches_expiry_watch (expires_on, id) WHERE
              qty_remaining > 0 AND expires_on IS NOT NULL AND expiry_alert_stage <> 'EXPIRED' (the job's scan).
LAYER:      migrations
Revision:   0039  (down: 0038)
Created:    2026-11-12

DOWNGRADE: drops the index, the trigger, the table and the columns; removes the permission's grants / overrides and
           the permission itself (no code at 0038 checks it).

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - NOT NULL column on a big table -> add nullable, backfill in batches, then add NOT NULL (expand/contract)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0039"
down_revision: str | Sequence[str] | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSION = "inventory:valuation_read"
DESCRIPTION = "View stock valuation (batch costs, expired value) for an outlet or across outlets"
ROLES = ("ADMIN", "ACCOUNTANT", "INVENTORY_MANAGER", "OUTLET_MANAGER")

STAGE_FN = """
CREATE FUNCTION inventory_batch_expiry_stage() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    old_rank int := CASE OLD.expiry_alert_stage WHEN 'NONE' THEN 0 WHEN 'SOON' THEN 1 ELSE 2 END;
    new_rank int := CASE NEW.expiry_alert_stage WHEN 'NONE' THEN 0 WHEN 'SOON' THEN 1 ELSE 2 END;
BEGIN
    IF NEW.expires_on IS DISTINCT FROM OLD.expires_on THEN
        NEW.expiry_alert_stage := 'NONE';  -- a corrected use-by date is alerted afresh
        RETURN NEW;
    END IF;
    IF new_rank < old_rank THEN
        RAISE EXCEPTION 'expiry_alert_stage only moves forward (% -> %)', OLD.expiry_alert_stage,
            NEW.expiry_alert_stage USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$
"""


def upgrade() -> None:
    op.add_column("inventory_items", sa.Column("expiry_warn_days", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_inventory_items_expiry_warn_days"),
        "inventory_items",
        "expiry_warn_days IS NULL OR expiry_warn_days BETWEEN 0 AND 365",
    )
    op.add_column("inventory_stock", sa.Column("par_level", sa.Integer(), nullable=True))
    op.execute(
        "ALTER TABLE inventory_stock ADD CONSTRAINT ck_inventory_stock_par_level"
        " CHECK (par_level IS NULL OR par_level >= reorder_level) NOT VALID"
    )
    op.execute("ALTER TABLE inventory_stock VALIDATE CONSTRAINT ck_inventory_stock_par_level")
    op.add_column(
        "inventory_batches",
        sa.Column("expiry_alert_stage", sa.String(length=8), server_default="NONE", nullable=False),
    )
    op.execute(
        "ALTER TABLE inventory_batches ADD CONSTRAINT ck_inventory_batches_expiry_alert_stage"
        " CHECK (expiry_alert_stage IN ('NONE', 'SOON', 'EXPIRED')) NOT VALID"
    )
    op.execute("ALTER TABLE inventory_batches VALIDATE CONSTRAINT ck_inventory_batches_expiry_alert_stage")
    op.execute(STAGE_FN)
    op.execute(
        "CREATE TRIGGER inventory_batch_expiry_stage BEFORE UPDATE OF expires_on, expiry_alert_stage"
        " ON inventory_batches FOR EACH ROW EXECUTE FUNCTION inventory_batch_expiry_stage()"
    )
    op.create_table(
        "inventory_digest_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("items", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("kind IN ('LOW_STOCK')", name=op.f("ck_inventory_digest_runs_kind")),
        sa.CheckConstraint("items >= 0", name=op.f("ck_inventory_digest_runs_items")),
        sa.ForeignKeyConstraint(
            ["outlet_id"],
            ["outlets.id"],
            name=op.f("fk_inventory_digest_runs_outlet_id_outlets"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inventory_digest_runs")),
    )
    op.create_index(
        "uq_inventory_digest_runs_outlet_day", "inventory_digest_runs", ["outlet_id", "local_date", "kind"], unique=True
    )
    # the permission + its default grants (system roles only), idempotent
    op.execute(
        sa.text(
            "INSERT INTO permissions (code, module, description) VALUES (:code, 'inventory', :d)"
            " ON CONFLICT (code) DO NOTHING"
        ).bindparams(code=PERMISSION, d=DESCRIPTION)
    )
    op.execute(
        sa.text(
            "INSERT INTO role_permissions (role_id, permission_code)"
            " SELECT id, :code FROM roles WHERE is_system AND name = ANY(:roles) ON CONFLICT DO NOTHING"
        ).bindparams(sa.bindparam("roles", type_=sa.ARRAY(sa.String)), code=PERMISSION, roles=list(ROLES))
    )
    create_index_concurrently(
        "ix_inventory_batches_expiry_watch",
        "inventory_batches",
        ["expires_on", "id"],
        where="qty_remaining > 0 AND expires_on IS NOT NULL AND expiry_alert_stage <> 'EXPIRED'",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_inventory_batches_expiry_watch")  # commits on its own, before the rest
    op.execute(sa.text("DELETE FROM user_permission_overrides WHERE permission_code = :c").bindparams(c=PERMISSION))
    op.execute(sa.text("DELETE FROM role_permissions WHERE permission_code = :c").bindparams(c=PERMISSION))
    op.execute(sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=PERMISSION))
    op.drop_index("uq_inventory_digest_runs_outlet_day", table_name="inventory_digest_runs")
    op.drop_table("inventory_digest_runs")
    op.execute("DROP TRIGGER inventory_batch_expiry_stage ON inventory_batches")
    op.execute("DROP FUNCTION inventory_batch_expiry_stage()")
    # explicit names: drop_constraint would apply the naming convention a second time (ck_<table>_ck_<table>_...)
    op.execute("ALTER TABLE inventory_batches DROP CONSTRAINT ck_inventory_batches_expiry_alert_stage")
    op.drop_column("inventory_batches", "expiry_alert_stage")
    op.execute("ALTER TABLE inventory_stock DROP CONSTRAINT ck_inventory_stock_par_level")
    op.drop_column("inventory_stock", "par_level")
    op.execute("ALTER TABLE inventory_items DROP CONSTRAINT ck_inventory_items_expiry_warn_days")
    op.drop_column("inventory_items", "expiry_warn_days")
