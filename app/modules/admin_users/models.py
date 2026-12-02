"""
PURPOSE:    Staff account for the admin surface (JWT aud="admin"): admins, managers, cashiers, chefs, riders.
LAYER:      modules / admin_users (persistence)
DEPENDS ON: common.base.models, modules.auth.subject
USED BY:    modules/auth (admin auth service), scripts/seed_super_admin.py, app.db_models

RULE: permissions come from roles (modules/rbac). "Super admin" = holds the SUPER_ADMIN role globally (the 2a
      `is_superuser` placeholder column was removed in migration 0006). `status` ACTIVE/DISABLED is the API's
      is_active flag.
"""

from __future__ import annotations

from sqlalchemy import Boolean, CheckConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, SoftDeleteMixin, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.auth.subject import STATUS_CHECK, AuthSubjectMixin


class AdminUser(UUIDPrimaryKeyMixin, AuthSubjectMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base):
    """A staff member."""

    __tablename__ = "admin_users"

    email: Mapped[str] = mapped_column(String(254), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(16), default=None)
    twofa_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        CheckConstraint(STATUS_CHECK, name="status"),
        # PERF: admin login by email.
        Index("uq_admin_users_email", "email", unique=True, postgresql_where=text("deleted_at IS NULL")),
    )
