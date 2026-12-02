"""
PURPOSE:    `migration_undo_log`: what a data migration changed, recorded so its downgrade can reverse EXACTLY that.
LAYER:      core (migrations support, persistence)
DEPENDS ON: common.base.models
USED BY:    app.core.permission_migrations (writes on upgrade, reads + deletes on downgrade), migration 0013 (creates
            the table), 0014+

RULE: this table is NOT audit history. It has no FK to audit_logs and is EXCLUDED from partitioning and from every
      retention / pruning job: a downgrade must never depend on rows a retention job may have deleted (audit_logs
      will be partitioned and pruned). Rows are deleted only by the downgrade that consumes them.
PERF: tiny (one row per data-migration step); no index beyond the PK.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import Base


class MigrationUndoLog(Base):
    """One reversible step of a data migration (e.g. a permission rename)."""

    __tablename__ = "migration_undo_log"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    revision: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)  # the step that WROTE the row ("upgrade")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
