"""RBAC (roles, permissions, assignments, overrides) + audit_logs; super admin becomes a role.

PURPOSE:    Phase 2b. Permissions/roles are seeded from static_data by scripts/seed_rbac.py (idempotent); this migration
            creates the SUPER_ADMIN system role itself so the 2a `admin_users.is_superuser` flag can be converted
            into a global SUPER_ADMIN assignment before the column is dropped (no admin loses access).
LAYER:      migrations
Revision:   0006  (down: 0005)

Indexes (new tables, plain CREATE INDEX):
  permissions PK(code)                              catalogue + FK target
  uq_roles_name                                     role by name (seed upsert, create conflicts)
  role_permissions PK(role_id, permission_code)     a role's permissions (leading column)
  ix_role_permissions_permission_code               which roles grant X; FK index
  uq_user_roles_user_role_outlet (NULLS NOT DISTINCT) no duplicate grant; leading column = a user's assignments
  ix_user_roles_role_id                             holders of a role (delete guard, last-SUPER_ADMIN count)
  uq_user_permission_overrides_user_perm_outlet (NULLS NOT DISTINCT) one override per scope; a user's overrides
  ix_user_permission_overrides_permission_code      FK index
  ix_audit_logs_created_at_brin (BRIN)              time-range scans on an append-only table
  ix_audit_logs_entity                              history of one entity, newest first
  ix_audit_logs_actor                               what one admin did, newest first
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "permissions",
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("module", sa.String(32), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_permissions"),
    )
    op.create_table(
        "roles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.PrimaryKeyConstraint("id", name="pk_roles"),
        sa.CheckConstraint("name ~ '^[A-Z][A-Z0-9_]{1,63}$'", name="name_format"),
    )
    op.create_index("uq_roles_name", "roles", ["name"], unique=True)
    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission_code", sa.String(64), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("role_id", "permission_code", name="pk_role_permissions"),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name="fk_role_permissions_role_id_roles", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"], ["permissions.code"], name="fk_role_permissions_permission_code_permissions"
        ),
    )
    op.create_index("ix_role_permissions_permission_code", "role_permissions", ["permission_code"])
    op.create_table(
        "user_roles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_user_roles"),
        sa.ForeignKeyConstraint(
            ["admin_user_id"], ["admin_users.id"], name="fk_user_roles_admin_user_id_admin_users", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["role_id"], ["roles.id"], name="fk_user_roles_role_id_roles", ondelete="RESTRICT"),
    )
    op.create_index(
        "uq_user_roles_user_role_outlet",
        "user_roles",
        ["admin_user_id", "role_id", "outlet_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index("ix_user_roles_role_id", "user_roles", ["role_id"])
    op.create_table(
        "user_permission_overrides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("permission_code", sa.String(64), nullable=False),
        sa.Column("effect", sa.String(8), nullable=False),
        sa.Column("outlet_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_user_permission_overrides"),
        sa.CheckConstraint("effect IN ('ALLOW', 'DENY')", name="effect"),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["admin_users.id"],
            name="fk_user_permission_overrides_admin_user_id_admin_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"], ["permissions.code"], name="fk_user_permission_overrides_permission_code_permissions"
        ),
    )
    op.create_index(
        "uq_user_permission_overrides_user_perm_outlet",
        "user_permission_overrides",
        ["admin_user_id", "permission_code", "outlet_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index("ix_user_permission_overrides_permission_code", "user_permission_overrides", ["permission_code"])
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("actor_audience", sa.String(16), nullable=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("entity_type", sa.String(32), nullable=False),
        sa.Column("entity_id", sa.String(64), nullable=True),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("after", postgresql.JSONB(), nullable=True),
        sa.Column("request_id", sa.String(128), nullable=True),
        sa.Column("trace_id", sa.String(32), nullable=True),
        sa.Column("ip", sa.String(45), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_audit_logs"),
    )
    op.create_index("ix_audit_logs_created_at_brin", "audit_logs", ["created_at"], postgresql_using="brin")
    op.create_index("ix_audit_logs_entity", "audit_logs", ["entity_type", "entity_id", sa.text("created_at DESC")])
    op.create_index("ix_audit_logs_actor", "audit_logs", ["actor_id", sa.text("created_at DESC")])

    # Data: SUPER_ADMIN system role, and every 2a `is_superuser` admin becomes a GLOBAL holder of it.
    super_admin_id = str(uuid.uuid4())
    op.execute(
        sa.text(
            "INSERT INTO roles (id, name, description, is_system) VALUES "
            "(CAST(:id AS uuid), 'SUPER_ADMIN', 'Platform owner: implicit ALL permissions. Seed-only.', true)"
        ).bindparams(id=super_admin_id)
    )
    op.execute(
        sa.text(
            "INSERT INTO user_roles (id, admin_user_id, role_id, outlet_id) "
            "SELECT gen_random_uuid(), id, CAST(:role AS uuid), NULL FROM admin_users WHERE is_superuser"
        ).bindparams(role=super_admin_id)
    )
    op.drop_column("admin_users", "is_superuser")


def downgrade() -> None:
    op.add_column(
        "admin_users", sa.Column("is_superuser", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )
    op.execute(
        "UPDATE admin_users SET is_superuser = true WHERE id IN ("
        " SELECT ur.admin_user_id FROM user_roles ur JOIN roles r ON r.id = ur.role_id"
        " WHERE r.name = 'SUPER_ADMIN' AND ur.outlet_id IS NULL)"
    )
    op.drop_table("audit_logs")
    op.drop_table("user_permission_overrides")
    op.drop_table("user_roles")
    op.drop_table("role_permissions")
    op.drop_table("roles")
    op.drop_table("permissions")
