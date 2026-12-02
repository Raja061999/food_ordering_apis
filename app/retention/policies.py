"""
PURPOSE:    What each table keeps and how one prune BATCH finds its victims without a new index:
              PkRange   - UUIDv7 primary key = creation-time order: `id > :after AND id < :boundary AND <predicate>`,
                          keyset over the PK (outbox_events, dead_letters, dlq_replays, scheduler_runs, otp_codes,
                          action_tokens).
              ScopedPk  - the same per leading PK column value (processed_events: PK (consumer, event_id)).
              TidRange  - no usable index (the criterion is updated in place): walk the heap N pages per batch with a
                          TID range scan (consumer_offsets_by_aggregate by updated_at; an index on updated_at would
                          make every high-water upsert a non-HOT update).
              AuthSessions - dead sessions (expired / revoked + grace) by PK range, their refresh tokens first in
                          batches, then the sessions.
            Every batch locks its victims FOR UPDATE SKIP LOCKED (never waits behind live traffic) and deletes them by
            `= ANY(ARRAY(...))`, which plans as a PK / TID lookup (`IN (subquery)` planned a seq scan: ADR 0017).
LAYER:      retention (persistence)
DEPENDS ON: SQLAlchemy (text), common.ids
USED BY:    retention.pruner, scheduler.registry, scripts/prune.py, tests

RULE: a predicate may only delete rows that can never be needed again; the BOUNDARY only bounds the scan.
      Boundary = uuid7_floor(cutoff + 1 h): ids come from app clocks, the hour absorbs clock skew; the predicate on
      the real timestamp column is what decides.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.ids import uuid7_floor
from app.core.config import Settings

NIL = uuid.UUID(int=0)
_LAST = "(SELECT id FROM v ORDER BY id DESC LIMIT 1) AS last"  # keyset cursor: the batch's highest id
SKEW_MARGIN = timedelta(hours=1)


@dataclass(slots=True)
class Batch:
    """One batch's effect: rows per table, the next cursor, and whether the table is done for this run."""

    rows: dict[str, int]
    cursor: Any
    done: bool


class RetentionPolicy(Protocol):
    """
    PATTERN:      Strategy (one victim-finding strategy per table shape).
    WHY:          The right access path differs per table (PK time order, composite PK, in-place updates, parent +
                  children); the pruner loop (batches, timeouts, pauses, max runtime, leadership checks) does not.
    HOW TO EXTEND: a new table = a PkRange(...) entry in `policies()` if its PK is UUIDv7; otherwise a new strategy
                  with `start()` + `batch()`. Set `guarded=True` if the rows protect redeliveries (dedupe).
    USED BY:      retention.pruner.
    """

    @property
    def table(self) -> str: ...

    @property
    def guarded(self) -> bool: ...

    def retention(self, settings: Settings) -> timedelta: ...

    def start(self) -> Any: ...

    async def batch(
        self, session: AsyncSession, *, cutoff: datetime, cursor: Any, limit: int, dry_run: bool
    ) -> Batch: ...


def _boundary(cutoff: datetime) -> uuid.UUID:
    return uuid7_floor(int((cutoff + SKEW_MARGIN).timestamp() * 1000))


@dataclass(frozen=True, slots=True)
class PkRange:
    """UUIDv7-PK tables. `predicate` uses :cutoff and decides; the PK range only bounds the scan."""

    table: str
    predicate: str
    keep: Callable[[Settings], timedelta]
    guarded: bool = False

    def retention(self, settings: Settings) -> timedelta:
        return self.keep(settings)

    def start(self) -> uuid.UUID:
        return NIL

    def statement(self, *, dry_run: bool) -> str:
        """The batch SQL (params :after :boundary :cutoff :limit); exposed for the plan tests."""
        victims = (
            f"SELECT id FROM {self.table} WHERE id > :after AND id < :boundary AND ({self.predicate})"
            f" ORDER BY id LIMIT :limit"
        )
        if dry_run:
            return f"WITH v AS ({victims}) SELECT count(*) AS n, {_LAST} FROM v"
        return (
            f"WITH v AS ({victims} FOR UPDATE SKIP LOCKED),"
            f" gone AS (DELETE FROM {self.table} WHERE id = ANY(ARRAY(SELECT id FROM v)) RETURNING 1)"
            f" SELECT (SELECT count(*) FROM gone) AS n, {_LAST}"
        )

    async def batch(
        self, session: AsyncSession, *, cutoff: datetime, cursor: uuid.UUID, limit: int, dry_run: bool
    ) -> Batch:
        params = {"after": cursor, "boundary": _boundary(cutoff), "cutoff": cutoff, "limit": limit}
        row = (await session.execute(text(self.statement(dry_run=dry_run)), params)).one()
        n = int(row.n)
        return Batch({self.table: n}, row.last or cursor, done=n < limit)


@dataclass(frozen=True, slots=True)
class ScopedPk:
    """PK (scope, <uuid7 id>): keyset per scope value (scopes listed by a loose index scan of the PK)."""

    table: str
    scope_column: str
    id_column: str
    predicate: str
    keep: Callable[[Settings], timedelta]
    guarded: bool = False

    def retention(self, settings: Settings) -> timedelta:
        return self.keep(settings)

    def start(self) -> tuple[list[str] | None, int, uuid.UUID]:
        return (None, 0, NIL)  # (scopes, index, after)

    async def _scopes(self, session: AsyncSession) -> list[str]:
        sc, t = self.scope_column, self.table
        sql = (
            f"WITH RECURSIVE s AS (SELECT min({sc}) AS v FROM {t}"
            f" UNION ALL SELECT (SELECT min({sc}) FROM {t} WHERE {sc} > s.v) FROM s WHERE s.v IS NOT NULL)"
            f" SELECT v FROM s WHERE v IS NOT NULL"
        )
        return list((await session.scalars(text(sql))).all())

    def statement(self, *, dry_run: bool) -> str:
        """The batch SQL (params :scope :after :boundary :cutoff :limit); exposed for the plan tests."""
        sc, idc, t = self.scope_column, self.id_column, self.table
        victims = (
            f"SELECT {idc} AS id FROM {t} WHERE {sc} = :scope AND {idc} > :after AND {idc} < :boundary"
            f" AND ({self.predicate}) ORDER BY {idc} LIMIT :limit"
        )
        if dry_run:
            return f"WITH v AS ({victims}) SELECT count(*) AS n, {_LAST} FROM v"
        return (
            f"WITH v AS ({victims} FOR UPDATE SKIP LOCKED),"
            f" gone AS (DELETE FROM {t} WHERE {sc} = :scope AND {idc} = ANY(ARRAY(SELECT id FROM v)) RETURNING 1)"
            f" SELECT (SELECT count(*) FROM gone) AS n, {_LAST}"
        )

    async def batch(self, session: AsyncSession, *, cutoff: datetime, cursor: Any, limit: int, dry_run: bool) -> Batch:
        scopes, index, after = cursor
        if scopes is None:
            scopes = await self._scopes(session)
        if index >= len(scopes):
            return Batch({self.table: 0}, (scopes, index, after), done=True)
        t = self.table
        params = {
            "scope": scopes[index],
            "after": after,
            "boundary": _boundary(cutoff),
            "cutoff": cutoff,
            "limit": limit,
        }
        row = (await session.execute(text(self.statement(dry_run=dry_run)), params)).one()
        n = int(row.n)
        if n < limit:  # this scope is done: next scope from the start
            return Batch({t: n}, (scopes, index + 1, NIL), done=index + 1 >= len(scopes))
        return Batch({t: n}, (scopes, index, row.last), done=False)


@dataclass(frozen=True, slots=True)
class TidRange:
    """Heap walk: `pages_per_batch` pages per batch via a TID range scan; `predicate` decides."""

    table: str
    predicate: str
    keep: Callable[[Settings], timedelta]
    guarded: bool = False
    pages_per_batch: int = 64

    def retention(self, settings: Settings) -> timedelta:
        return self.keep(settings)

    def start(self) -> tuple[int, int | None]:
        return (0, None)  # (next page, relation size in pages)

    def statement(self, *, dry_run: bool) -> str:
        """The batch SQL (params :lo :hi as (block, offset) tuples, :cutoff); exposed for the plan tests."""
        victims = (
            f"SELECT ctid FROM {self.table} WHERE ctid >= CAST(:lo AS tid) AND ctid < CAST(:hi AS tid)"
            f" AND ({self.predicate})"
        )
        if dry_run:
            return f"SELECT count(*) FROM ({victims}) v"
        return (
            f"WITH v AS ({victims} FOR UPDATE SKIP LOCKED),"
            f" gone AS (DELETE FROM {self.table} WHERE ctid = ANY(ARRAY(SELECT ctid FROM v)) RETURNING 1)"
            f" SELECT count(*) FROM gone"
        )

    async def batch(
        self, session: AsyncSession, *, cutoff: datetime, cursor: tuple[int, int | None], limit: int, dry_run: bool
    ) -> Batch:
        page, pages = cursor
        if pages is None:
            pages = int(
                await session.scalar(
                    text("SELECT pg_relation_size(CAST(:t AS regclass)) / current_setting('block_size')::int"),
                    {"t": self.table},
                )
                or 0
            )
        if page >= pages:
            return Batch({self.table: 0}, (page, pages), done=True)
        hi = page + self.pages_per_batch
        params = {"lo": (page, 0), "hi": (hi, 0), "cutoff": cutoff}  # asyncpg encodes a tid as (block, offset)
        n = int(await session.scalar(text(self.statement(dry_run=dry_run)), params) or 0)
        return Batch({self.table: n}, (hi, pages), done=hi >= pages)


@dataclass(frozen=True, slots=True)
class AuthSessions:
    """
    Dead sessions + their refresh tokens.

    RULE (reuse detection): a refresh token is deleted only once its SESSION is expired or revoked for longer than
    the grace (AUTH_RETENTION_GRACE_DAYS). Tokens go first, in batches of `limit`; a session row goes once it has none.
    """

    table: str = "auth_sessions"
    guarded: bool = False
    sessions_per_chunk: int = 500

    def retention(self, settings: Settings) -> timedelta:
        return timedelta(days=settings.AUTH_RETENTION_GRACE_DAYS)

    def start(self) -> tuple[uuid.UUID, list[uuid.UUID]]:
        return (NIL, [])  # (after session id, the current chunk of dead sessions)

    async def batch(
        self,
        session: AsyncSession,
        *,
        cutoff: datetime,
        cursor: tuple[uuid.UUID, list[uuid.UUID]],
        limit: int,
        dry_run: bool,
    ) -> Batch:
        after, chunk = cursor
        if not chunk:
            chunk = list(
                (
                    await session.scalars(
                        text(
                            "SELECT id FROM auth_sessions WHERE id > :after AND id < :boundary"
                            " AND (revoked_at < :cutoff OR expires_at < :cutoff) ORDER BY id LIMIT :n"
                        ),
                        {"after": after, "boundary": _boundary(cutoff), "cutoff": cutoff, "n": self.sessions_per_chunk},
                    )
                ).all()
            )
            if not chunk:
                return Batch({"refresh_tokens": 0, "auth_sessions": 0}, (after, []), done=True)
        last = chunk[-1]
        if dry_run:
            tokens = int(
                await session.scalar(
                    text("SELECT count(*) FROM refresh_tokens WHERE session_id = ANY(:ids)"), {"ids": chunk}
                )
                or 0
            )
            return Batch(
                {"refresh_tokens": tokens, "auth_sessions": len(chunk)},
                (last, []),
                done=len(chunk) < self.sessions_per_chunk,
            )
        tokens = int(
            await session.scalar(
                text(
                    "WITH v AS (SELECT ctid FROM refresh_tokens WHERE session_id = ANY(:ids) LIMIT :limit"
                    " FOR UPDATE SKIP LOCKED),"
                    " gone AS (DELETE FROM refresh_tokens WHERE ctid = ANY(ARRAY(SELECT ctid FROM v)) RETURNING 1)"
                    " SELECT count(*) FROM gone"
                ),
                {"ids": chunk, "limit": limit},
            )
            or 0
        )
        if tokens >= limit:  # more tokens in this chunk: same chunk next batch
            return Batch({"refresh_tokens": tokens, "auth_sessions": 0}, (after, chunk), done=False)
        # Re-check "dead" at delete time (defense in depth); ON DELETE CASCADE removes any token added meanwhile.
        sessions = int(
            await session.scalar(
                text(
                    "WITH gone AS (DELETE FROM auth_sessions WHERE id = ANY(:ids)"
                    " AND (revoked_at < :cutoff OR expires_at < :cutoff) RETURNING 1) SELECT count(*) FROM gone"
                ),
                {"ids": chunk, "cutoff": cutoff},
            )
            or 0
        )
        return Batch(
            {"refresh_tokens": tokens, "auth_sessions": sessions},
            (last, []),
            done=len(chunk) < self.sessions_per_chunk,
        )


def _days(attr: str) -> Callable[[Settings], timedelta]:
    return lambda s: timedelta(days=getattr(s, attr))


def _hours(attr: str) -> Callable[[Settings], timedelta]:
    return lambda s: timedelta(hours=getattr(s, attr))


def policies() -> tuple[RetentionPolicy, ...]:
    """Every pruned table. NOT here on purpose: flag_changes, audit_logs, migration_undo_log (never pruned)."""
    return (
        # Only PUBLISHED rows; an unpublished row is never pruned (the oldest-unpublished-age alert covers it).
        PkRange("outbox_events", "published_at IS NOT NULL AND published_at < :cutoff", _days("OUTBOX_RETENTION_DAYS")),
        ScopedPk(
            "processed_events",
            "consumer",
            "event_id",
            "processed_at < :cutoff",
            _days("DEDUPE_RETENTION_DAYS"),
            guarded=True,
        ),
        TidRange("consumer_offsets_by_aggregate", "updated_at < :cutoff", _days("DEDUPE_RETENTION_DAYS"), guarded=True),
        # "Resolved" = REPLAYED or ACKNOWLEDGED. ARRIVED rows are never pruned (alert on their age instead).
        PkRange(
            "dead_letters",
            "status IN ('REPLAYED', 'ACKNOWLEDGED') AND resolved_at < :cutoff",
            _days("DEDUPE_RETENTION_DAYS"),
            guarded=True,
        ),
        PkRange(
            "dlq_replays", "coalesce(finished_at, started_at) < :cutoff", _days("DEDUPE_RETENTION_DAYS"), guarded=True
        ),
        PkRange(
            "scheduler_runs",
            "status <> 'RUNNING' AND coalesce(finished_at, started_at, created_at) < :cutoff",
            _days("SCHEDULER_RUNS_RETENTION_DAYS"),
        ),
        # 6a: webhook event ids seen (replay protection). Kept WEBHOOK_EVENT_RETENTION_DAYS (> WEBHOOK_MAX_AGE_S: an
        # event older than the window is refused by age, so its id is no longer needed).
        ScopedPk(
            "payment_webhook_events",
            "provider",
            "event_id",
            "received_at < :cutoff",
            _days("WEBHOOK_EVENT_RETENTION_DAYS"),
        ),
        # 8c-2: the low-stock digest's dedupe keys (one per outlet-local day); only today's / yesterday's matter.
        PkRange("inventory_digest_runs", "created_at < :cutoff", _days("INVENTORY_DIGEST_RUN_RETENTION_DAYS")),
        PkRange("otp_codes", "(consumed_at < :cutoff OR expires_at < :cutoff)", _hours("OTP_RETENTION_HOURS")),
        PkRange("action_tokens", "(used_at < :cutoff OR expires_at < :cutoff)", _days("ACTION_TOKEN_RETENTION_DAYS")),
        # Rotated (used) refresh tokens past their OWN expiry + grace, whatever the session state: reuse detection
        # can only ever see an UNEXPIRED token (the refresh JWT's exp is verified first), so unexpired used tokens stay.
        PkRange(
            "refresh_tokens", "used_at IS NOT NULL AND expires_at < :cutoff", _hours("REFRESH_TOKEN_PRUNE_GRACE_HOURS")
        ),
        AuthSessions(),
        # Identity tombstones (ADR 0020): kept IDENTITY_TOMBSTONE_RETENTION_MONTHS (default 24), then pruned. A live
        # account linked before that keeps its `linked_customer_ids` (ids, not identity data).
        PkRange(
            "customer_identity_tombstones",
            "created_at < :cutoff",
            lambda s: timedelta(days=s.IDENTITY_TOMBSTONE_RETENTION_MONTHS * 365 // 12),
        ),
        # Idempotency keys (5b, ADR 0021): answered keys past their replay window (IDEMPOTENCY_KEY_TTL_HOURS from
        # creation). IN_PROGRESS keys are never pruned: their saga is live (the recovery job finishes it first).
        PkRange("idempotency_keys", "status = 'COMPLETED' AND expires_at < :cutoff", lambda s: timedelta(0)),
        # Checkout sagas (5b): terminal ones, CHECKOUT_SAGA_RETENTION_DAYS after their last change (the order keeps
        # its own snapshot; the saga is only the attempt's bookkeeping).
        PkRange(
            "checkout_sagas",
            "state IN ('COMPLETED', 'FAILED') AND updated_at < :cutoff",
            _days("CHECKOUT_SAGA_RETENTION_DAYS"),
        ),
        # Carts (5a-1): ACTIVE ones that expired (guest 7 d / customer 30 d after the last change) and MERGED /
        # CHECKED_OUT ones, `CART_PRUNE_GRACE_DAYS` later; lines cascade. TID walk: `expires_at` slides on EVERY cart
        # change, so an index on it would make each change a non-HOT update (same reasoning as the high-water table).
        TidRange(
            "carts",
            "(status = 'ACTIVE' AND expires_at < :cutoff) OR (status <> 'ACTIVE' AND updated_at < :cutoff)",
            _days("CART_PRUNE_GRACE_DAYS"),
        ),
    )


def policy_named(table: str) -> RetentionPolicy:
    for policy in policies():
        if policy.table == table:
            return policy
    raise KeyError(table)
