"""
PURPOSE:    SQLAlchemy declarative Base with constraint/index NAMING CONVENTIONS, and the standard model mixins:
            UUIDv7 primary key, created/updated timestamps, soft delete, created_by/updated_by, optimistic version.
LAYER:      common / base (persistence)
DEPENDS ON: SQLAlchemy 2.0, common.ids
USED BY:    every ORM model (Phase 2+), alembic/env.py (target_metadata)

Why naming conventions: Alembic autogenerate and `op.drop_constraint()` need deterministic names. Without them
Postgres invents names (`orders_outlet_id_fkey`) that differ across environments and break down-migrations.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Integer, MetaData, Uuid, func
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

from app.common.ids import uuid7

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base. RULE: every datetime column is timezone-aware and stored in UTC."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 - SQLAlchemy reads this class attribute
        datetime: DateTime(timezone=True),
        uuid.UUID: Uuid(as_uuid=True),
    }


class UUIDPrimaryKeyMixin:
    """`id` = UUIDv7 generated in Python (no DB round-trip; time-ordered, see docs/adr/0002)."""

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7, sort_order=-100)


class TimestampMixin:
    """`created_at` / `updated_at` set by the database clock (one clock for all app instances)."""

    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False, sort_order=90)
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False, sort_order=91
    )


class SoftDeleteMixin:
    """
    Soft delete via `deleted_at`. BaseRepository hides these rows by default.

    PERF: when a table is soft-deletable, its hot indexes should be PARTIAL (`WHERE deleted_at IS NULL`).
    """

    deleted_at: Mapped[datetime | None] = mapped_column(default=None, sort_order=92)

    @property
    def is_deleted(self) -> bool:
        """True once soft-deleted."""
        return self.deleted_at is not None

    def mark_deleted(self) -> None:
        """Soft-delete in memory; persisted on flush. Pair with AuditMixin.updated_by for who deleted it."""
        self.deleted_at = datetime.now(UTC)


class AuditMixin:
    """
    `created_by` / `updated_by`: id of the acting user (customer or staff).

    No FK on purpose: actors live in two tables (customers, admin users), and audit columns must survive user
    deletion. The full before/after history lives in audit_logs (Phase 11).
    """

    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None, sort_order=93)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(default=None, sort_order=94)


class OptimisticLockMixin:
    """
    `version` column managed by SQLAlchemy's version counter (SPEC 2.7 optimistic locking).

    Every UPDATE becomes `... WHERE id = :id AND version = :seen`; zero rows matched raises StaleDataError,
    which `@retry_on_conflict` (Phase 8) retries with jitter.
    """

    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1", sort_order=95)

    @declared_attr.directive
    def __mapper_args__(cls) -> dict[str, Any]:  # noqa: N805 - declared_attr receives the mapped class
        return {"version_id_col": cls.__table__.c.version}  # type: ignore[attr-defined]
