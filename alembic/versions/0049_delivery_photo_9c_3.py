"""delivery photo: a rider's handover / doorstep photo (9c-3)

PURPOSE:    Phase 9c-3 (ADR 0047):
            - file_uploads: category + `delivery_photo` and state + `PURGED` (CHECK swaps: NOT VALID, then VALIDATE);
              CONCURRENTLY: ix_file_uploads_delivery_photo_live (the purge job's queue: live delivery photos only);
            - deliveries: + photo_upload_id (nullable FK -> file_uploads, added NOT VALID then VALIDATEd: no long
              lock on the hot table), CHECK photo_has_rider; CONCURRENTLY: uq_deliveries_photo_upload (one upload is
              the photo of at most one delivery);
            - permission delivery:photo_read (EXPLICIT_ONLY in the catalogue) granted by name to OUTLET_MANAGER,
              DELIVERY_MANAGER and SUPPORT_AGENT.
            The new column is NULL (metadata-only).
LAYER:      migrations
Revision:   0049  (down: 0048)
Created:    2026-12-01

DOWNGRADE: refuses (the CHECK swaps fail) while a delivery_photo upload or a PURGED upload exists: delete those
first (dev-DB reset). Otherwise drops the indexes, the column, the permission and restores both CHECKs.

Checklist (see alembic/README.md):
  - new index on an existing table -> create_index_concurrently() (no transaction, IF NOT EXISTS)
  - a FK / CHECK on an existing table -> NOT VALID, then VALIDATE (SHARE UPDATE EXCLUSIVE, writes keep flowing)
  - downgrade() is real and tested (upgrade -> downgrade -> upgrade)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_helpers import create_index_concurrently, drop_index_concurrently

revision: str = "0049"
down_revision: str | Sequence[str] | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen here (a migration never imports a changing enum).
OLD_CATEGORIES = ("product_image", "kyc_document", "ticket_attachment", "bulk_csv", "video", "invoice_pdf")
CATEGORIES = (*OLD_CATEGORIES, "delivery_photo")
OLD_STATES = ("INITIATED", "UPLOADED", "PROCESSING", "READY", "REJECTED", "ABORTED", "EXPIRED", "FAILED")
STATES = (*OLD_STATES, "PURGED")
GRANTS = {"delivery:photo_read": ("OUTLET_MANAGER", "DELIVERY_MANAGER", "SUPPORT_AGENT")}
DESCRIPTIONS = {
    "delivery:photo_read": "See a rider's photo of a handover or a doorstep (proof of delivery). Every view is "
    "audited; only the re-encoded copy (no camera metadata) is ever shown",
}


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ('" + "', '".join(values) + "')"


def _check(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _swap(table: str, name: str, expr: str) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    _check(table, name, expr)


def upgrade() -> None:
    _swap("file_uploads", "ck_file_uploads_category", _in("category", CATEGORIES))
    _swap("file_uploads", "ck_file_uploads_state", _in("state", STATES))

    op.add_column("deliveries", sa.Column("photo_upload_id", sa.Uuid(), nullable=True))
    op.execute(
        "ALTER TABLE deliveries ADD CONSTRAINT fk_deliveries_photo_upload_id_file_uploads"
        " FOREIGN KEY (photo_upload_id) REFERENCES file_uploads (id) NOT VALID"
    )
    op.execute("ALTER TABLE deliveries VALIDATE CONSTRAINT fk_deliveries_photo_upload_id_file_uploads")
    _check("deliveries", "ck_deliveries_photo_has_rider", "photo_upload_id IS NULL OR rider_id IS NOT NULL")

    for code, roles in GRANTS.items():
        op.execute(
            sa.text(
                "INSERT INTO permissions (code, module, description) VALUES (:code, :module, :d)"
                " ON CONFLICT (code) DO NOTHING"
            ).bindparams(code=code, module=code.split(":", 1)[0], d=DESCRIPTIONS[code])
        )
        op.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_code)"
                " SELECT id, :code FROM roles WHERE is_system AND name = ANY(:roles) ON CONFLICT DO NOTHING"
            ).bindparams(sa.bindparam("roles", type_=sa.ARRAY(sa.String)), code=code, roles=list(roles))
        )

    # ---- indexes on existing tables: CONCURRENTLY (each commits on its own)
    create_index_concurrently(
        "uq_deliveries_photo_upload",
        "deliveries",
        ["photo_upload_id"],
        unique=True,
        where="photo_upload_id IS NOT NULL",
    )
    create_index_concurrently(
        "ix_file_uploads_delivery_photo_live",
        "file_uploads",
        ["created_at"],
        where="category = 'delivery_photo' AND state IN ('READY', 'FAILED')",
    )


def downgrade() -> None:
    drop_index_concurrently("ix_file_uploads_delivery_photo_live")  # each commits on its own, before the rest
    drop_index_concurrently("uq_deliveries_photo_upload")
    for code in GRANTS:
        for table, column in (
            ("user_permission_overrides", "permission_code"),
            ("role_permissions", "permission_code"),
        ):
            op.execute(sa.text(f"DELETE FROM {table} WHERE {column} = :c").bindparams(c=code))  # noqa: S608 - constants
        op.execute(sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=code))
    op.execute("ALTER TABLE deliveries DROP CONSTRAINT ck_deliveries_photo_has_rider")
    op.drop_constraint("fk_deliveries_photo_upload_id_file_uploads", "deliveries", type_="foreignkey")
    op.drop_column("deliveries", "photo_upload_id")
    _swap("file_uploads", "ck_file_uploads_state", _in("state", OLD_STATES))  # fails while a PURGED upload exists
    _swap("file_uploads", "ck_file_uploads_category", _in("category", OLD_CATEGORIES))  # fails while a photo exists
