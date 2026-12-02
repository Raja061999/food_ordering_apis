"""
PURPOSE:    RBAC tables: permissions (catalogue), roles, role_permissions, user_roles (optionally outlet-scoped),
            user_permission_overrides (ALLOW/DENY, optionally outlet-scoped).
LAYER:      modules / rbac (persistence)
DEPENDS ON: common.base.models, modules.admin_users.models
USED BY:    modules.rbac.repository / seed / service, app.db_models

RULE: `outlet_id` is NULL for a GLOBAL grant; otherwise it references outlets.id (FK added in migration 0008).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin

OVERRIDE_EFFECTS = ("ALLOW", "DENY")


class Permission(Base):
    """One `module:action` permission. Synced from static_data.permissions_catalogue (append-only)."""

    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Role(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """A named bundle of permissions. System roles come from static_data.default_roles and cannot be deleted."""

    __tablename__ = "roles"

    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint("name ~ '^[A-Z][A-Z0-9_]{1,63}$'", name="name_format"),
        # PERF/RULE: lookup by name (seed upsert, create-conflict check); names are unique.
        Index("uq_roles_name", "name", unique=True),
    )


class RolePermission(Base):
    """Permission granted by a role."""

    __tablename__ = "role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True)
    permission_code: Mapped[str] = mapped_column(ForeignKey("permissions.code"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)

    __table_args__ = (
        # PERF: "which roles grant X" (impact of a catalogue change, escalation reviews); FK index.
        Index("ix_role_permissions_permission_code", "permission_code"),
    )


class UserRole(UUIDPrimaryKeyMixin, Base):
    """Role assigned to an admin user, globally (outlet_id NULL) or for one outlet."""

    __tablename__ = "user_roles"

    admin_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False)
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("outlets.id", ondelete="RESTRICT"), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)

    __table_args__ = (
        # RULE + PERF: no duplicate assignment (NULL outlet = global counts as a value), and its leading column
        # serves "all assignments of a user" (the permission load).
        Index(
            "uq_user_roles_user_role_outlet",
            "admin_user_id",
            "role_id",
            "outlet_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        # PERF: holders of a role (delete-role guard, last-SUPER_ADMIN count); FK index.
        Index("ix_user_roles_role_id", "role_id"),
    )


class UserPermissionOverride(UUIDPrimaryKeyMixin, Base):
    """Per-user ALLOW / DENY of one permission, globally or for one outlet. RULE: DENY beats any grant."""

    __tablename__ = "user_permission_overrides"

    admin_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False)
    permission_code: Mapped[str] = mapped_column(ForeignKey("permissions.code"), nullable=False)
    effect: Mapped[str] = mapped_column(String(8), nullable=False)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("outlets.id", ondelete="RESTRICT"), default=None)
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)

    __table_args__ = (
        CheckConstraint("effect IN ('ALLOW', 'DENY')", name="effect"),
        # RULE + PERF: one override per (user, permission, scope); leading column serves the permission load.
        Index(
            "uq_user_permission_overrides_user_perm_outlet",
            "admin_user_id",
            "permission_code",
            "outlet_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        # PERF: FK index for permission_code.
        Index("ix_user_permission_overrides_permission_code", "permission_code"),
    )
