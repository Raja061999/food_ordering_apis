"""
PURPOSE:    audit_logs: append-only record of every admin write (actor, action, entity, before/after JSON, request id).
LAYER:      modules / audit (persistence)
DEPENDS ON: common.base.models
USED BY:    modules.audit.decorator (@audit_log), Phase 11 audit endpoints / reports

PERF: append-only and time-ordered -> BRIN on created_at (tiny index, great for time-range scans); the
      (entity_type, entity_id, created_at DESC) b-tree serves "history of this role/user". Monthly partitioning +
      retention arrive in Phase 11 (SPEC 2.5).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.common.base.models import Base, UUIDPrimaryKeyMixin

JsonColumn = JSON().with_variant(JSONB(), "postgresql")


class AuditLog(UUIDPrimaryKeyMixin, Base):
    """One audited write."""

    __tablename__ = "audit_logs"

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    actor_audience: Mapped[str | None] = mapped_column(String(16), default=None)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), default=None)
    before: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, default=None)
    after: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, default=None)
    request_id: Mapped[str | None] = mapped_column(String(128), default=None)
    trace_id: Mapped[str | None] = mapped_column(String(32), default=None)
    ip: Mapped[str | None] = mapped_column(String(45), default=None)

    __table_args__ = (
        # PERF: time-range scans on an append-only table.
        Index("ix_audit_logs_created_at_brin", "created_at", postgresql_using="brin"),
        # PERF: "history of this entity", newest first.
        Index("ix_audit_logs_entity", "entity_type", "entity_id", text("created_at DESC")),
        # PERF: "what did this admin do".
        Index("ix_audit_logs_actor", "actor_id", text("created_at DESC")),
    )
