"""
PURPOSE:    The `Idempotency-Key` store (SPEC 2.7, ADR 0021) in Postgres: key + request hash + stored response,
            unique per (customer, scope, key). Same key + same body -> the stored answer (or the in-flight saga,
            resumed);
            same key + a different body -> 409 IDEMPOTENCY_KEY_REUSED.
LAYER:      modules / checkout (persistence + rules)
DEPENDS ON: SQLAlchemy, checkout.models, static_data.checkout
USED BY:    checkout.facade (claim / lookup), checkout.saga (complete in the final step's transaction),
            orders.changes (5c modify / cancel: lookup + insert_completed, scope ORDER), delivery.cash (9c-1: a
            cashier's rider cash deposit: staff_lookup + staff_insert_completed, scope RIDER_CASH, subject = the rider)

WHY POSTGRES (not Redis): the key row is inserted in the SAME transaction as the saga it starts and completed in
the SAME transaction as the saga's last step. An evicted or failed-over Redis key could allow a second order; a
committed row cannot. Redis still serializes concurrent checkouts (the lock), but correctness never depends on it.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import orjson
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7
from app.common.static_data.checkout import IdempotencyScope, IdempotencyStatus
from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import ConflictError
from app.modules.checkout.models import IdempotencyKey

KEY_MIN, KEY_MAX = 8, 80


class IdempotencyKeyReusedError(ConflictError):
    code = ErrorCode.IDEMPOTENCY_KEY_REUSED


class IdempotencyInProgressError(ConflictError):
    code = ErrorCode.IDEMPOTENCY_IN_PROGRESS


def request_hash(scope: IdempotencyScope, body: dict[str, Any]) -> str:
    """sha256 of scope + canonical body (sorted keys): key order or whitespace never makes a "different" body."""
    canonical = orjson.dumps({"scope": scope.value, "body": body}, option=orjson.OPT_SORT_KEYS)
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True, slots=True)
class KeyRecord:
    """A detached copy of an idempotency row (safe to use after its session is gone)."""

    status: IdempotencyStatus
    resource_id: uuid.UUID
    response_status: int | None
    response_body: dict[str, Any] | None

    @classmethod
    def of(cls, row: IdempotencyKey) -> KeyRecord:
        return cls(IdempotencyStatus(row.status), row.resource_id, row.response_status, row.response_body)


@dataclass(frozen=True, slots=True)
class Claim:
    """The outcome of presenting a key: `fresh` (no row yet), or the existing row (replay / resume)."""

    row: KeyRecord | None

    @property
    def fresh(self) -> bool:
        return self.row is None


class IdempotencyStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lookup(self, customer_id: uuid.UUID, scope: IdempotencyScope, key: str, body_hash: str) -> Claim:
        """PERF: uq_idempotency_keys_customer_scope_key. Raises IdempotencyKeyReusedError on a body mismatch."""
        row = (
            await self.session.scalars(
                select(IdempotencyKey).where(
                    IdempotencyKey.customer_id == customer_id,
                    IdempotencyKey.scope == scope,
                    IdempotencyKey.key == key,
                )
            )
        ).one_or_none()
        if row is not None and row.request_hash != body_hash:
            raise IdempotencyKeyReusedError()
        return Claim(KeyRecord.of(row) if row is not None else None)

    async def insert(
        self,
        customer_id: uuid.UUID,
        scope: IdempotencyScope,
        key: str,
        body_hash: str,
        resource_id: uuid.UUID,
        ttl: timedelta,
    ) -> bool:
        """
        INSERT ... ON CONFLICT DO NOTHING in the caller's transaction (with the saga). False = another request with
        the same key won the race: the caller rolls back and looks the key up again.
        """
        stmt = (
            insert(IdempotencyKey)
            .values(
                id=uuid7(),
                customer_id=customer_id,
                scope=scope.value,
                key=key,
                request_hash=body_hash,
                status=IdempotencyStatus.IN_PROGRESS.value,
                resource_id=resource_id,
                expires_at=datetime.now(UTC) + ttl,
            )
            .on_conflict_do_nothing(index_elements=["customer_id", "scope", "key"])
            .returning(IdempotencyKey.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def insert_completed(
        self,
        customer_id: uuid.UUID,
        scope: IdempotencyScope,
        key: str,
        body_hash: str,
        status: int,
        body: dict[str, Any],
        ttl: timedelta,
    ) -> bool:
        """
        5c order operations: the key row is born COMPLETED with its answer, in the SAME transaction as the change it
        names (modify / cancel are one transaction, no saga). False = the same key won elsewhere meanwhile: the
        caller rolls back and answers from that row (or 409 IDEMPOTENCY_KEY_REUSED for another request).
        """
        stmt = (
            insert(IdempotencyKey)
            .values(
                id=uuid7(),
                customer_id=customer_id,
                scope=scope.value,
                key=key,
                request_hash=body_hash,
                status=IdempotencyStatus.COMPLETED.value,
                resource_id=uuid7(),  # the operation (a modify / cancel has no saga)
                response_status=status,
                response_body=body,
                expires_at=datetime.now(UTC) + ttl,
            )
            .on_conflict_do_nothing(index_elements=["customer_id", "scope", "key"])
            .returning(IdempotencyKey.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    # ------------------------------------------------------------------ 9c-1: staff keys (owner = an admin user)
    async def staff_lookup(
        self, admin_user_id: uuid.UUID, scope: IdempotencyScope, subject_id: uuid.UUID, key: str, body_hash: str
    ) -> Claim:
        """A staff key, per (staff user, scope, subject). PERF: uq_idempotency_keys_admin_scope_subject_key."""
        row = (
            await self.session.scalars(
                select(IdempotencyKey).where(
                    IdempotencyKey.admin_user_id == admin_user_id,
                    IdempotencyKey.scope == scope,
                    IdempotencyKey.subject_id == subject_id,
                    IdempotencyKey.key == key,
                )
            )
        ).one_or_none()
        if row is not None and row.request_hash != body_hash:
            raise IdempotencyKeyReusedError()
        return Claim(KeyRecord.of(row) if row is not None else None)

    async def staff_insert_completed(
        self,
        admin_user_id: uuid.UUID,
        scope: IdempotencyScope,
        subject_id: uuid.UUID,
        key: str,
        body_hash: str,
        status: int,
        body: dict[str, Any],
        ttl: timedelta,
    ) -> bool:
        """Born COMPLETED in the transaction of the change it names (like insert_completed). False = it exists."""
        stmt = (
            insert(IdempotencyKey)
            .values(
                id=uuid7(),
                admin_user_id=admin_user_id,
                subject_id=subject_id,
                scope=scope.value,
                key=key,
                request_hash=body_hash,
                status=IdempotencyStatus.COMPLETED.value,
                resource_id=uuid7(),
                response_status=status,
                response_body=body,
                expires_at=datetime.now(UTC) + ttl,
            )
            .on_conflict_do_nothing(
                index_elements=["admin_user_id", "scope", "subject_id", "key"],
                index_where=IdempotencyKey.admin_user_id.is_not(None),
            )
            .returning(IdempotencyKey.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def complete(self, resource_id: uuid.UUID, status: int, body: dict[str, Any]) -> None:
        """Store the final answer (in the transaction of the saga's last step)."""
        row = (
            await self.session.scalars(
                select(IdempotencyKey).where(IdempotencyKey.resource_id == resource_id).with_for_update()
            )
        ).one_or_none()
        if row is None:  # pragma: no cover - the key is inserted with the saga
            return
        row.status = IdempotencyStatus.COMPLETED
        row.response_status = status
        row.response_body = body
