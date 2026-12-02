"""
PURPOSE:    Feature-flag persistence: `feature_flags` (current state, optimistic version) and `flag_changes`
            (append-only history: who, when, why, before/after).
LAYER:      modules / flags (persistence)
DEPENDS ON: common.base.models
USED BY:    modules.flags (service snapshot load, admin service), migration 0014

RULES enforced by the database:
  - one row per key; rollout_bps 0..10000
  - flag_changes is APPEND-ONLY: a trigger rejects UPDATE and DELETE (migration 0014), for every role
PERF: both tables are tiny (one row per registered flag; a few changes per day). No index beyond the PK and the unique
      key: the snapshot loads the whole table, and history lookups scan a handful of rows (docs/INDEXES.md).
SAFETY: FeatureFlag must NOT declare its own `__mapper_args__` (it would shadow OptimisticLockMixin's version
      counter, the 3c-1 Coupon bug); tests/unit/test_optimistic_lock_models.py guards it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.common.base.models import AuditMixin, Base, OptimisticLockMixin, TimestampMixin, UUIDPrimaryKeyMixin

FLAG_CHANGE_ACTIONS = ("create", "update", "kill", "unkill", "revert")


class FeatureFlag(UUIDPrimaryKeyMixin, TimestampMixin, AuditMixin, OptimisticLockMixin, Base):
    """Current state of one registered flag."""

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rollout_bps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rules: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    client_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (CheckConstraint("rollout_bps BETWEEN 0 AND 10000", name="rollout_bps_range"),)


class FlagChange(UUIDPrimaryKeyMixin, Base):
    """One change to a flag. Append-only (DB trigger)."""

    __tablename__ = "flag_changes"

    flag_key: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    actor_audience: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    after: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    version_after: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("action IN ('" + "', '".join(FLAG_CHANGE_ACTIONS) + "')", name="action"),
        CheckConstraint("length(btrim(reason)) >= 3", name="reason_required"),
    )
