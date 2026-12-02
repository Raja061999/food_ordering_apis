"""
PURPOSE:    Where a message goes, read at SEND time from the recipient's account (Phase 10a-1, ADR 0048): a customer's
            or a staff member's phone (SMS, WhatsApp), email, or inbox (in_app). Push needs registered devices (10a-2):
            until then it has no destination.
LAYER:      modules / notifications (application)
DEPENDS ON: customers.models, admin_users.models, static_data.notifications
USED BY:    notifications.dispatch (inside the claim transaction), notifications.router_admin (the test send)

WHY AT SEND TIME: a queued message never copies a phone number or an email into a log table; a number changed
since the request is honoured; a deleted account (soft-deleted, its contact details scrubbed at deletion: ADR 0020)
gets nothing (RECIPIENT_GONE).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.static_data.notification_templates import Channel
from app.common.static_data.notifications import Reason, RecipientKind
from app.modules.admin_users.models import AdminUser
from app.modules.customers.models import Customer
from app.modules.notifications.providers import INBOX


@dataclass(frozen=True, slots=True)
class Contact:
    """An account's contact details (None = not set)."""

    name: str
    phone: str | None
    email: str | None


@dataclass(frozen=True, slots=True)
class Resolved:
    """A destination, or why there is none."""

    destination: str | None
    reason: Reason | None = None


async def contact_of(session: AsyncSession, kind: RecipientKind, recipient_id: uuid.UUID) -> Contact | None:
    """The live account's contact details; None when it does not exist or was deleted."""
    model: type[Customer] | type[AdminUser] = Customer if kind is RecipientKind.CUSTOMER else AdminUser
    row = (
        await session.execute(
            select(model.name, model.phone, model.email).where(model.id == recipient_id, model.deleted_at.is_(None))
        )
    ).first()
    return None if row is None else Contact(row.name, row.phone, row.email)


def destination_for(contact: Contact, channel: Channel) -> Resolved:
    """The channel's destination on this account."""
    if channel is Channel.IN_APP:
        return Resolved(INBOX)
    if channel in (Channel.SMS, Channel.WHATSAPP):
        value = contact.phone
    elif channel is Channel.EMAIL:
        value = contact.email
    else:  # PUSH: device registration is 10a-2
        value = None
    return Resolved(value) if value else Resolved(None, Reason.NO_DESTINATION)


async def resolve(session: AsyncSession, kind: RecipientKind, recipient_id: uuid.UUID, channel: Channel) -> Resolved:
    """Destination of `recipient_id` on `channel` right now."""
    contact = await contact_of(session, kind, recipient_id)
    if contact is None:
        return Resolved(None, Reason.RECIPIENT_GONE)
    return destination_for(contact, channel)
