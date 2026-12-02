"""
PURPOSE:    Identity tombstones of deleted accounts: write them on deletion, and LINK a live account to the deleted
            accounts that used the same phone / email (so delete + re-register cannot reset per-user coupon limits or
            the first-order rule).
LAYER:      modules / customers (domain service)
DEPENDS ON: core.config (OTP pepper ring: key held OUTSIDE the database), core.security.hashing, customers models
USED BY:    modules.customers.profile_service (deletion, contact change), modules.auth.service_customer (registration
            verify), coupons (usage counts read `customers.linked_customer_ids`)

SAFETY: a tombstone is HMAC(pepper[key_id], "identity-tombstone" | kind | identifier): pseudonymous data
        (re-identifiable only with the key, which lives in the secret store, not the DB). Lookups try EVERY configured
        key, so a pepper rotation does not break the link. Plaintext identifiers are never stored or logged.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security.hashing import hmac_hex
from app.modules.customers.models import Customer, IdentityTombstone


def tombstone_hash(pepper: str, kind: str, identifier: str) -> str:
    """Keyed HMAC of an identifier of a deleted account (domain-separated from OTP hashes)."""
    return hmac_hex(pepper, "identity-tombstone", kind, identifier.lower())


def identifiers(customer: Customer) -> list[tuple[str, str]]:
    """(kind, value) pairs of the customer's current identifiers."""
    return [(kind, value) for kind, value in (("PHONE", customer.phone), ("EMAIL", customer.email)) if value]


def write_tombstones(session: AsyncSession, settings: Settings, customer: Customer) -> int:
    """Stage one tombstone per identifier under the ACTIVE key (call before scrubbing the row)."""
    key_id = settings.OTP_PEPPER_ACTIVE_ID
    pepper = settings.otp_peppers()[key_id]
    pairs = identifiers(customer)
    for kind, value in pairs:
        session.add(
            IdentityTombstone(
                kind=kind, key_id=key_id, identifier_hash=tombstone_hash(pepper, kind, value), customer_id=customer.id
            )
        )
    return len(pairs)


def _hashes(settings: Settings, pairs: Iterable[tuple[str, str]]) -> list[str]:
    return [tombstone_hash(pepper, kind, value) for pepper in settings.otp_peppers().values() for kind, value in pairs]


async def link_previous_accounts(
    session: AsyncSession, settings: Settings, customer: Customer, *, verified: frozenset[str]
) -> list[uuid.UUID]:
    """
    Add the deleted accounts that used one of this customer's VERIFIED identifiers to `linked_customer_ids`
    (idempotent union). `verified` = the kinds proven by an OTP in this flow: {"PHONE"} at registration (the
    registration email is NOT verified, so it never links), the confirmed contact on a contact change.
    RULE: the link is silent: no response, message or error ever reveals it.
    PERF: ix_customer_identity_tombstones_hash, one statement.
    """
    hashes = _hashes(settings, [(kind, value) for kind, value in identifiers(customer) if kind in verified])
    if not hashes:
        return list(customer.linked_customer_ids or [])
    found = (
        await session.scalars(
            select(IdentityTombstone.customer_id).where(IdentityTombstone.identifier_hash.in_(hashes)).distinct()
        )
    ).all()
    merged = sorted({*(customer.linked_customer_ids or []), *(cid for cid in found if cid != customer.id)})
    customer.linked_customer_ids = merged
    return merged
