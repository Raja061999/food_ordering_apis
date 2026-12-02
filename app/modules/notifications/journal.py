"""
PURPOSE:    The delivery log's writes (Phase 10a-1, ADR 0048): claim a delivery for one send (QUEUED -> SENDING with a
            lease), record its outcome (SENT / FAILED / SKIPPED), give it back (call never made -> QUEUED), shorten
            its lease (no answer: the next try may claim it at once), and open a row for a DIRECT send.
LAYER:      modules / notifications (persistence)
DEPENDS ON: notifications.models, notifications.recipients, static_data.notifications, core.uow
USED BY:    notifications.dispatch (claim), notifications.senders (the Template Method's log step), the direct path

SAFETY: every write after the claim is guarded by (id, state = 'SENDING', attempts = the claim's attempt): a consumer
whose lease ran out and whose delivery was claimed again by someone else can never overwrite the newer attempt's
outcome. Every write is its own short transaction (no transaction is ever open across a provider call).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.ids import uuid7
from app.common.static_data.notification_templates import Channel, NotificationEvent
from app.common.static_data.notifications import REPLAYABLE_REASONS, DeliveryState, Reason, RecipientKind
from app.core.uow import UnitOfWork
from app.modules.notifications.models import NotificationDelivery
from app.modules.notifications.recipients import resolve

D = NotificationDelivery
S = DeliveryState


@dataclass(frozen=True, slots=True)
class Claim:
    """A delivery claimed for one send: everything the sender needs, nothing it must read again."""

    id: uuid.UUID
    event: NotificationEvent
    channel: Channel
    destination: str
    params: dict[str, Any]
    attempts: int  # this attempt's number: the guard of every later write


@dataclass(frozen=True, slots=True)
class ClaimResult:
    """`claim` is set when this consumer must send; otherwise `outcome` says why not."""

    claim: Claim | None
    outcome: str  # claimed | duplicate | busy | missing | expired | skipped


async def claim(
    factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID, *, lease_s: int, replay: bool
) -> ClaimResult:
    """
    Decide, under the delivery's row lock, whether this consumer sends it now (one short transaction).

    STEP 1 lock the row (FOR UPDATE: two consumers holding the same command serialize here);
    STEP 2 settled already -> duplicate; claimed by someone whose lease is still running -> busy (retry later);
    STEP 3 past expires_at -> EXPIRED; no destination -> SKIPPED (both final, both on the record);
    STEP 4 SENDING, attempts + 1, lease = DB now + lease_s.
    """
    async with UnitOfWork(factory) as uow:
        s = uow.session
        found = (
            await s.execute(select(D, func.now().label("db_now")).where(D.id == delivery_id).with_for_update())
        ).first()
        if found is None:
            return ClaimResult(None, "missing")
        row, now = found[0], found[1]
        state = S(row.state)
        if state is S.FAILED and replay and row.reason in {r.value for r in REPLAYABLE_REASONS}:
            pass  # RULE: only an operator's DLQ replay re-opens a failure, and only one whose cause was outside it
        elif state in (S.SENT, S.FAILED, S.EXPIRED, S.SKIPPED):
            return ClaimResult(None, "duplicate")
        elif state is S.SENDING and row.claimed_until is not None and row.claimed_until > now:
            return ClaimResult(None, "busy")
        if row.expires_at is not None and row.expires_at <= now:
            await _finish(s, row, S.EXPIRED, Reason.EXPIRED)
            await uow.commit()
            return ClaimResult(None, "expired")
        resolved = await resolve(s, RecipientKind(row.recipient_kind), row.recipient_id, Channel(row.channel))
        if resolved.destination is None:
            await _finish(s, row, S.SKIPPED, resolved.reason)
            await uow.commit()
            return ClaimResult(None, "skipped")
        row.state = S.SENDING.value
        row.attempts += 1
        row.claimed_until = now + timedelta(seconds=lease_s)
        row.reason = None
        row.updated_at = now
        attempt = row.attempts
        result = Claim(
            row.id,
            NotificationEvent(row.event),
            Channel(row.channel),
            resolved.destination,
            dict(row.params),
            attempt,
        )
        await uow.commit()
    return ClaimResult(result, "claimed")


async def _finish(s: AsyncSession, row: NotificationDelivery, state: DeliveryState, reason: Reason | None) -> None:
    row.state = state.value
    row.reason = reason.value if reason else None
    row.claimed_until = None
    row.updated_at = func.now()
    await s.flush()


def _guard(delivery_id: uuid.UUID, attempts: int) -> Any:
    return (D.id == delivery_id) & (D.state == S.SENDING.value) & (D.attempts == attempts)


async def record(
    factory: async_sessionmaker[AsyncSession],
    delivery_id: uuid.UUID,
    attempts: int,
    *,
    state: DeliveryState,
    reason: Reason | None = None,
    provider: str | None = None,
    provider_message_id: str | None = None,
    provider_code: str | None = None,
    destination_masked: str | None = None,
) -> bool:
    """Record a FINAL outcome of the claimed attempt. False = the attempt no longer owns the row (someone else does)."""
    values: dict[str, Any] = {
        "state": state.value,
        "reason": reason.value if reason else None,
        "claimed_until": None,
        "updated_at": func.now(),
        "provider": provider,
        "provider_message_id": provider_message_id,
        "provider_code": provider_code,
        "destination_masked": destination_masked,
    }
    if state is S.SENT:
        values["sent_at"] = func.now()
    return await _update(factory, delivery_id, attempts, values)


async def release(factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID, attempts: int) -> bool:
    """The call was never made (breaker open, bulkhead full): back to QUEUED, sendable by the next try."""
    values: dict[str, Any] = {"state": S.QUEUED.value, "reason": Reason.NOT_CALLED.value, "claimed_until": None}
    values["updated_at"] = func.now()
    return await _update(factory, delivery_id, attempts, values)


async def end_lease(factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID, attempts: int) -> bool:
    """No answer (outcome unknown): stays SENDING, but the next try (same key) may claim it immediately."""
    return await _update(factory, delivery_id, attempts, {"claimed_until": func.now(), "updated_at": func.now()})


async def _update(
    factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID, attempts: int, values: dict[str, Any]
) -> bool:
    async with UnitOfWork(factory) as uow:
        done = await uow.session.execute(
            update(D).where(_guard(delivery_id, attempts)).values(**values).returning(D.id)
        )
        owned = done.first() is not None
        await uow.commit()
    return owned


async def open_direct(
    factory: async_sessionmaker[AsyncSession],
    *,
    event: NotificationEvent,
    channel: Channel,
    recipient: tuple[RecipientKind, uuid.UUID] | None,
    lease_s: int,
) -> uuid.UUID:
    """A row for a DIRECT send (a secret-bearing message): SENDING from the start, no params (CHECK)."""
    delivery_id = uuid7()
    kind, rid = recipient if recipient else (None, None)
    async with UnitOfWork(factory) as uow:
        await uow.session.execute(
            insert(D).values(
                id=delivery_id,
                event=event.value,
                channel=channel.value,
                recipient_kind=kind.value if kind else None,
                recipient_id=rid,
                direct=True,
                state=S.SENDING.value,
                attempts=1,
                claimed_until=func.now() + timedelta(seconds=lease_s),
            )
        )
        await uow.commit()
    return delivery_id


async def read(factory: async_sessionmaker[AsyncSession], delivery_id: uuid.UUID) -> NotificationDelivery | None:
    async with factory() as session:
        row: NotificationDelivery | None = await session.get(D, delivery_id)
        return row
