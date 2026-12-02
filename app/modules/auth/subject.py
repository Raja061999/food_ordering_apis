"""
PURPOSE:    AuthSubjectMixin: the columns every authenticatable account shares (customers, admin users), so session,
            lockout and token-version logic is written once for both audiences.
LAYER:      modules / auth (persistence)
DEPENDS ON: SQLAlchemy, static_data.auth
USED BY:    modules.customers.models.Customer, modules.admin_users.models.AdminUser
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.common.static_data.auth import AccountStatus

STATUS_CHECK = "status IN ('" + "', '".join(AccountStatus) + "')"


class AuthSubjectMixin:
    """
    `password_hash` (Argon2id, nullable for OTP-only customers), `status`, `token_version`, `last_login_at`.

    RULE: bumping `token_version` invalidates every access token issued before (tokens carry `ver`).
    """

    password_hash: Mapped[str | None] = mapped_column(String(255), default=None)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    last_login_at: Mapped[datetime | None] = mapped_column(default=None)

    @property
    def is_active(self) -> bool:
        """Only ACTIVE accounts may hold valid tokens."""
        return self.status == AccountStatus.ACTIVE
