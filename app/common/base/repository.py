"""
PURPOSE:    Generic async repository: get / get-or-404 / exists / keyset list / add / soft delete, with soft-deleted
            rows hidden by default and a hard page-size cap.
LAYER:      common / base (persistence)
DEPENDS ON: SQLAlchemy AsyncSession, common.base.models, core.exceptions
USED BY:    modules/*/repository.py (subclass and set `model`)

RULE: repositories never commit. The Unit of Work owns the transaction (core/uow.py).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, ClassVar

from sqlalchemy import Select, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.base.models import Base, SoftDeleteMixin
from app.core.exceptions import NotFoundError

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


class BaseRepository[ModelT: Base]:
    """
    Data access for one aggregate root.

    Subclass with `model = Order`; add query methods that state their index in a `# PERF:` comment.
    """

    model: ClassVar[type[Any]]

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------ query building
    def _select(self, *, include_deleted: bool = False) -> Select[tuple[ModelT]]:
        stmt: Select[tuple[ModelT]] = select(self.model)
        if not include_deleted and issubclass(self.model, SoftDeleteMixin):
            stmt = stmt.where(self.model.deleted_at.is_(None))
        return stmt

    # ------------------------------------------------------------ reads
    async def get(
        self, entity_id: uuid.UUID, *, include_deleted: bool = False, for_update: bool = False
    ) -> ModelT | None:
        """
        Fetch by primary key.

        Params:
            for_update: SAFETY: `SELECT ... FOR UPDATE` row lock held until the UoW commits. When locking several
                rows, lock them in ascending id order everywhere to avoid deadlocks.
        """
        stmt = self._select(include_deleted=include_deleted).where(self.model.id == entity_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt)).one_or_none()

    async def get_or_raise(self, entity_id: uuid.UUID, *, for_update: bool = False) -> ModelT:
        """Like `get`, but raises NotFoundError (-> 404 envelope) when missing or soft-deleted."""
        entity = await self.get(entity_id, for_update=for_update)
        if entity is None:
            raise NotFoundError(f"{self.model.__name__} not found")
        return entity

    async def exists(self, entity_id: uuid.UUID) -> bool:
        """Cheap existence check (`SELECT EXISTS(...)`), ignores soft-deleted rows."""
        inner = self._select().where(self.model.id == entity_id)
        return bool(await self.session.scalar(select(exists(inner))))

    async def list_page(
        self, *, limit: int = DEFAULT_PAGE_SIZE, before_id: uuid.UUID | None = None
    ) -> Sequence[ModelT]:
        """
        Newest-first keyset page.

        PERF: keyset on the UUIDv7 primary key (time-ordered), so page N costs the same as page 1, unlike OFFSET
        which scans and discards N*limit rows. Pass the last id of the previous page as `before_id`.
        RULE: `limit` is capped at MAX_PAGE_SIZE whatever the caller asks for.
        """
        limit = max(1, min(limit, MAX_PAGE_SIZE))
        stmt = self._select().order_by(self.model.id.desc()).limit(limit)
        if before_id is not None:
            stmt = stmt.where(self.model.id < before_id)
        return (await self.session.scalars(stmt)).all()

    # ------------------------------------------------------------ writes
    async def add(self, entity: ModelT) -> ModelT:
        """Stage a new entity and flush so DB defaults/constraints apply now (errors surface in the service)."""
        self.session.add(entity)
        await self.session.flush()
        return entity

    async def soft_delete(self, entity: ModelT, *, actor_id: uuid.UUID | None = None) -> None:
        """Soft-delete (requires SoftDeleteMixin); records `updated_by` when the model has AuditMixin."""
        if not isinstance(entity, SoftDeleteMixin):
            raise TypeError(f"{type(entity).__name__} does not support soft delete")
        entity.mark_deleted()
        if actor_id is not None and hasattr(entity, "updated_by"):
            entity.updated_by = actor_id
        await self.session.flush()
