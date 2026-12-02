"""
PURPOSE:    One-time codes: issue (hashed, TTL, supersedes older codes), throttle per destination (cooldown + hourly
            cap), deliver through the NotificationSenderCreator Factory Method, verify under a row lock with an
            attempt cap.
LAYER:      modules / auth
DEPENDS ON: modules.auth.repository (otp_codes), modules.notifications.senders, core.security.hashing, Redis, UoW
USED BY:    customer and admin auth services (register, OTP login, password reset, admin 2FA)

SAFETY:
  - code_hash = HMAC(pepper[key_id], key_id | otp_id | purpose | channel | destination | code). Binding purpose and
    destination means a code (or a copied hash) is worthless for any other purpose or destination, even if a row
    is tampered with. destination_hash = HMAC(pepper[key_id], channel | destination).
  - 7c-2: an optional `binding` (e.g. "bill:<id>:amount:<paise>" for a counter wallet payment) joins the HMAC, so a
    code approves exactly what the customer was told in the message, nothing else.
  - Key rotation: `key_id` is stored on every row; new codes use OTP_PEPPER_ACTIVE_ID, verification uses the row's
    key, and lookups try every configured key, so codes issued just before a rotation keep working.
  - The plaintext code exists only in memory until delivered (and, with the dev `mock` provider only, in the
    10-minute mailbox).
  - Codes come from `secrets` (CSPRNG), compared in constant time.
  - A wrong guess increments `attempts` and is COMMITTED before the error is raised; otherwise the request's
    rollback would erase it and the cap would never trigger.
  - Delivery happens after COMMIT (UoW.after_commit): a code is never sent for a row that was rolled back.
DELIVERY (10a-1, ADR 0048): an OTP is SECRET-BEARING, so it is sent DIRECTLY after COMMIT (creator.notify), never
through the outbox / Kafka: a code must not sit in outbox_events, a Kafka log or a DLQ, and the 10-minute retry tier
would deliver it expired. The send is still on the record (notification_deliveries: event, channel, masked
destination, outcome; no params, no body) and goes through the channel's bulkhead + breaker + timeout.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis

from app.common.ids import uuid7
from app.common.static_data.auth import OtpPurpose
from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.notification_templates import TEMPLATES, Channel, NotificationEvent
from app.common.static_data.notifications import RecipientKind
from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.core.logging import LoggerName, get_logger
from app.core.security.errors import (
    OtpAttemptsExceededError,
    OtpExpiredError,
    OtpInvalidError,
    TooManyRequestsError,
)
from app.core.security.hashing import constant_time_equals, hmac_hex, mask_identifier
from app.core.uow import UnitOfWork
from app.modules.auth.models import OtpCode
from app.modules.auth.repository import OtpRepository
from app.modules.auth.revocation import REDIS_ERRORS
from app.modules.notifications.senders import creator_for

log = get_logger()
security_log = get_logger(LoggerName.SECURITY)


@dataclass(frozen=True, slots=True)
class OtpDispatch:
    """What the client is told after requesting a code (never the code itself)."""

    sent_to: str  # masked destination
    expires_in_s: int
    resend_after_s: int


class OtpService:
    """Issue, deliver and verify OTPs inside the caller's Unit of Work."""

    def __init__(self, uow: UnitOfWork, container: Any) -> None:
        self.uow = uow
        self.container = container
        self.redis: Redis = container.redis
        self.settings: Settings = container.settings
        self.peppers = self.settings.otp_peppers()
        self.active_key_id = self.settings.OTP_PEPPER_ACTIVE_ID

    def destination_hash(self, channel: Channel, destination: str, key_id: str | None = None) -> str:
        """Stable, non-reversible key for a phone/email under one pepper key (default: the active one)."""
        key_id = key_id or self.active_key_id
        return hmac_hex(self.peppers[key_id], "otp-destination", channel.value, destination.lower())

    def _all_destination_hashes(self, channel: Channel, destination: str) -> list[str]:
        """The destination under EVERY configured key (rotation-safe lookup)."""
        return [self.destination_hash(channel, destination, key_id) for key_id in self.peppers]

    def code_hash(
        self,
        key_id: str,
        otp_id: uuid.UUID,
        purpose: str,
        channel: str,
        destination: str,
        code: str,
        binding: str | None = None,
    ) -> str:
        """HMAC binding the code to its key, row, purpose, channel and destination (+ the optional binding)."""
        parts = [key_id, str(otp_id), purpose, channel, destination.lower(), code]
        if binding is not None:  # absent = the pre-7c-2 hash, unchanged
            parts.append(binding)
        return hmac_hex(self.peppers[key_id], "otp-code", *parts)

    def dispatch_info(self, destination: str) -> OtpDispatch:
        """Response body for 'code sent' (identical whether or not an account exists)."""
        return OtpDispatch(
            sent_to=mask_identifier(destination),
            expires_in_s=self.settings.OTP_TTL_S,
            resend_after_s=self.settings.OTP_RESEND_COOLDOWN_S,
        )

    async def throttle(self, purpose: OtpPurpose, channel: Channel, destination: str) -> None:
        """
        Per-destination limits: one code per OTP_RESEND_COOLDOWN_S and OTP_MAX_PER_HOUR per hour (429 + Retry-After).

        RULE: called BEFORE checking whether an account exists, so unknown destinations are throttled identically.
        """
        digest = self.destination_hash(channel, destination)
        env = self.settings.ENV.value
        cooldown_key = infra_key(env, KeyPurpose.OTP_COOLDOWN, purpose.value, digest)
        hourly_key = infra_key(env, KeyPurpose.OTP_HOURLY, purpose.value, digest)
        try:
            if self.settings.OTP_RESEND_COOLDOWN_S > 0 and not await self.redis.set(
                cooldown_key, b"1", nx=True, ex=self.settings.OTP_RESEND_COOLDOWN_S
            ):
                raise TooManyRequestsError(
                    int(await self.redis.ttl(cooldown_key)), "Please wait before requesting a new code."
                )
            pipe = self.redis.pipeline(transaction=True)
            pipe.incr(hourly_key)
            pipe.expire(hourly_key, 3600, nx=True)
            sent_this_hour = int((await pipe.execute())[0])
            if sent_this_hour > self.settings.OTP_MAX_PER_HOUR:
                raise TooManyRequestsError(
                    int(await self.redis.ttl(hourly_key)), "Too many codes requested. Try later."
                )
        except REDIS_ERRORS as exc:
            raise ServiceUnavailableError() from exc

    async def issue(
        self,
        purpose: OtpPurpose,
        channel: Channel,
        destination: str,
        subject_id: uuid.UUID | None,
        *,
        binding: str | None = None,
        event: NotificationEvent = NotificationEvent.OTP,
        context: dict[str, str] | None = None,
    ) -> OtpDispatch:
        """
        Create a code (superseding older ones) and schedule its delivery for after COMMIT.

        The caller must `await uow.commit()`; nothing is sent otherwise.
        """
        repo = self.uow.repo(OtpRepository)
        digest = self.destination_hash(channel, destination)
        await repo.supersede_active(self._all_destination_hashes(channel, destination), purpose.value)
        otp_id = uuid7()
        code = f"{secrets.randbelow(10**self.settings.OTP_LENGTH):0{self.settings.OTP_LENGTH}d}"
        await repo.add(
            OtpCode(
                id=otp_id,
                purpose=purpose.value,
                channel=channel.value,
                destination_hash=digest,
                subject_id=subject_id,
                key_id=self.active_key_id,
                code_hash=self.code_hash(
                    self.active_key_id, otp_id, purpose.value, channel.value, destination, code, binding
                ),
                attempts=0,
                max_attempts=self.settings.OTP_MAX_ATTEMPTS,
                expires_at=datetime.now(UTC) + timedelta(seconds=self.settings.OTP_TTL_S),
            )
        )
        body = TEMPLATES[(event, channel)].format(
            otp=code, ttl_minutes=max(1, self.settings.OTP_TTL_S // 60), **(context or {})
        )
        creator = creator_for(channel, self.container)
        recipient = (_kind_of(purpose), subject_id) if subject_id is not None else None

        async def deliver() -> None:
            # PATTERN: Factory Method; the creator builds the channel's sender on its guarded provider (direct path)
            await creator.notify(destination, body, event=event, recipient=recipient)

        self.uow.after_commit(deliver)
        log.info("otp.issued", purpose=purpose.value, channel=channel.value, destination=mask_identifier(destination))
        return self.dispatch_info(destination)

    async def verify(
        self, purpose: OtpPurpose, channel: Channel, destination: str, code: str, *, binding: str | None = None
    ) -> OtpCode:
        """
        Consume the latest active code if `code` matches.

        Raises:
            OtpInvalidError:          no active code, or wrong code (attempt counted and committed).
            OtpExpiredError:          code older than OTP_TTL_S (it is consumed).
            OtpAttemptsExceededError: the cap was reached (code burned; request a new one).
        """
        repo = self.uow.repo(OtpRepository)
        row = await repo.latest_active_for_update(self._all_destination_hashes(channel, destination), purpose.value)
        if row is None or row.key_id not in self.peppers:
            raise OtpInvalidError()  # unknown key = issued under a key that has since been removed
        now = datetime.now(UTC)
        if row.expires_at <= now:
            row.consumed_at = now
            await self.uow.commit()
            raise OtpExpiredError()

        # The row's OWN purpose/channel are NOT trusted: we bind what the caller is verifying for.
        expected = self.code_hash(row.key_id, row.id, purpose.value, channel.value, destination, code, binding)
        if not constant_time_equals(expected, row.code_hash):
            row.attempts += 1
            exhausted = row.attempts >= row.max_attempts
            if exhausted:
                row.consumed_at = now
            # SAFETY: persist the failed attempt before raising (see module docstring).
            await self.uow.commit()
            if exhausted:
                security_log.warning(
                    "security.otp_attempts_exceeded",
                    purpose=purpose.value,
                    destination=mask_identifier(destination),
                    attempts=row.attempts,
                )
                raise OtpAttemptsExceededError()
            raise OtpInvalidError()

        row.consumed_at = now
        return row


_ADMIN_PURPOSES = frozenset({OtpPurpose.ADMIN_2FA, OtpPurpose.ADMIN_RESET_PASSWORD})


def _kind_of(purpose: OtpPurpose) -> RecipientKind:
    """Whose account an OTP's subject_id names (for the delivery log)."""
    return RecipientKind.ADMIN if purpose in _ADMIN_PURPOSES else RecipientKind.CUSTOMER
