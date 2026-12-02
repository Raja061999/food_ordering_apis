"""
PURPOSE:    The channel provider port (deliver one rendered message to one destination) and its adapters
            (Phase 10a-1, ADR 0048):
              - MockNotifyProvider: the SIMULATED SMS / email / push / WhatsApp provider of the local family
                (notifications are simulated, like payments): its own tables and connection pool, idempotent on our
                key, per-channel switches (outage, latency, refusals) and the Redis dev mailbox (last body per
                destination, 10 minutes, as since Phase 2a);
              - InboxProvider: the in_app "provider": the delivery row IS the inbox entry, nothing leaves the system;
              - NoProvider: no provider configured for the channel (the cloud family today): the message is SKIPPED
                (NO_PROVIDER) and logged masked, exactly the old "drop and log" behaviour, now on the record;
              - GuardedProvider: per channel, a BULKHEAD (a bounded number of calls in flight, a bounded wait for a
                slot), a CIRCUIT BREAKER and a per-call TIMEOUT around any provider.
LAYER:      modules / notifications (port + adapters)
DEPENDS ON: core.resilience (CircuitBreaker), core.metrics, notifications.models (the simulated provider's tables),
            Redis (dev mailbox), OpenTelemetry API
USED BY:    notifications.senders (the send step), infra.factory (one set per family), the dev router, tests

RULES:
  - a call is IDEMPOTENT ON ITS KEY (our delivery id): the same key is the same message at the simulated provider.
    Real SMS / WhatsApp APIs mostly have no such key: there the narrow window "the provider accepted it, we crashed
    before recording it" can send a message twice (at-least-once; ADR 0048 says so honestly);
  - three outcomes besides success: ProviderNotCalledError (breaker open / bulkhead full: NOTHING was sent, the
    delivery goes back to QUEUED), ProviderUnavailableError (no answer: the outcome is UNKNOWN, retried with the SAME
    key) and ProviderRejectedError (the provider answered no: permanent, never retried);
  - the body never reaches a log, a span or a metric label; destinations are masked.

HOW TO EXTEND: a real provider (MSG91, SES, FCM, WhatsApp Cloud) implements ChannelProvider (an Adapter: map its
errors to the three outcomes) and is returned by app.infra.factory for its family and channel.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import orjson
from opentelemetry import trace
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.common.static_data.cache_keys import KeyPurpose, infra_key
from app.common.static_data.notification_templates import Channel
from app.core.config import Settings
from app.core.logging import LoggerName, get_logger
from app.core.metrics import NOTIFICATION_IN_FLIGHT
from app.core.resilience import CircuitBreaker, CircuitOpenError
from app.core.security.hashing import mask_identifier
from app.modules.notifications.models import MockNotifyControl, MockNotifyMessage

log = get_logger(LoggerName.INTEGRATION)
tracer = trace.get_tracer("app.notifications.provider")
INBOX = "inbox"  # the in_app channel's destination: the recipient's own inbox


@dataclass(frozen=True, slots=True)
class Rendered:
    """What a channel sender hands to a provider (the shape each channel needs)."""

    body: str
    subject: str | None = None  # email
    title: str | None = None  # push
    template: str | None = None  # WhatsApp: the pre-approved template name (the event)


@dataclass(frozen=True, slots=True)
class ProviderReceipt:
    provider: str
    message_id: str


class ProviderUnavailableError(Exception):
    """No answer (down, timeout): retryable; the message MAY have been sent (retry with the SAME key)."""


class ProviderNotCalledError(ProviderUnavailableError):
    """The call was NOT made (breaker open, bulkhead full): nothing was sent; the delivery can go back to QUEUED."""


class ProviderRejectedError(Exception):
    """The provider ANSWERED and refused (invalid number, blocked recipient, ...): permanent, never retried."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NoProviderError(Exception):
    """No provider is configured for this channel: the message is skipped (NO_PROVIDER), not retried."""


class ChannelProvider(Protocol):
    name: str

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        """Deliver one message. Idempotent on `key` where the provider supports it."""
        ...


def mask_destination(channel: Channel, destination: str) -> str:
    """What the log keeps: a masked phone / email, or the kind of destination (inbox, device)."""
    if channel is Channel.IN_APP:
        return INBOX
    if channel is Channel.PUSH:
        return f"device:{destination[-4:]}" if len(destination) >= 8 else "device"
    return mask_identifier(destination)[:64]


def dev_mailbox_key(settings: Settings, channel: Channel, recipient: str) -> str:
    """Redis key of the dev mailbox entry for a destination (GET /debug/otp-mailbox reads it)."""
    return infra_key(settings.ENV.value, KeyPurpose.DEV_MAILBOX, channel.value, recipient)


# ---------------------------------------------------------------------------------------------- the simulated one
class MockNotifyProvider:
    """
    PATTERN:      Adapter (to a SIMULATED provider) behind the ChannelProvider port.
    WHY:          The pipeline's failure paths (outage, slow provider, refusal, a lost answer, the same key sent twice)
                  must be exercised end to end, across processes, without a real SMS / email account: the mock has
                  its own state, idempotency and switches, reachable only through the port.
    HOW TO EXTEND: switches live in mock_notify_control (one row per channel; PUT /debug/mock-notify/control).
    USED BY:      infra.factory.LocalInfraFactory.notification_providers, tests, the live run.
    """

    name = "mock"

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        settings: Settings,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.redis = redis
        self.settings = settings
        self._engine = engine

    @classmethod
    def standalone(cls, redis: Redis, settings: Settings) -> MockNotifyProvider:
        """Its OWN small pool, like the external system it imitates (a mock on the app's pool can deadlock it)."""
        engine = create_async_engine(
            settings.DATABASE_URL.get_secret_value(),
            pool_size=settings.MOCK_NOTIFY_POOL_SIZE,
            max_overflow=0,
            pool_pre_ping=True,
        )
        return cls(async_sessionmaker(engine, expire_on_commit=False), redis, settings, engine=engine)

    async def aclose(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        async with self.session_factory() as session:
            control = await session.get(MockNotifyControl, channel.value)
            down, latency_ms, reject = (
                (control.down, control.latency_ms, control.reject) if control else (False, 0, False)
            )
        if down:
            raise ProviderUnavailableError(f"mock {channel.value} provider is down (mock_notify_control.down)")
        if reject:
            raise ProviderRejectedError("MOCK_REJECTED")
        masked = mask_destination(channel, destination)
        async with self.session_factory() as session, session.begin():
            row = (
                await session.execute(
                    insert(MockNotifyMessage)
                    .values(
                        idempotency_key=key,
                        provider_message_id=f"mock-{secrets.token_hex(10)}",
                        channel=channel.value,
                        destination_masked=masked,
                        body_sha256=hashlib.sha256(content.body.encode()).hexdigest(),
                    )
                    # the provider's own idempotency: the same key again is the SAME message (counted, not re-sent)
                    .on_conflict_do_update(
                        index_elements=["idempotency_key"], set_={"calls": MockNotifyMessage.calls + 1}
                    )
                    .returning(MockNotifyMessage.provider_message_id, MockNotifyMessage.calls)
                )
            ).one()
        if row.calls == 1:  # what a developer reads at GET /debug/otp-mailbox (plaintext only here, 10 min TTL)
            entry = {"id": row.provider_message_id, "body": content.body, "sent_at": datetime.now(UTC).isoformat()}
            if content.subject:
                entry["subject"] = content.subject
            await self.redis.set(
                dev_mailbox_key(self.settings, channel, destination),
                orjson.dumps(entry),
                ex=self.settings.DEV_MAILBOX_TTL_S,
            )
        # A slow provider ACCEPTS, then answers late: a caller that times out meanwhile does not know the message went
        # out (the "lost answer" case: its retry sends the SAME key, and the provider counts a second call, not a
        # second message). PERF / BULKHEAD: slept with NO connection held, so a slow SMS "provider" never starves the
        # simulated email provider of the (shared) pool.
        if latency_ms:
            await asyncio.sleep(latency_ms / 1000)
        return ProviderReceipt(self.name, str(row.provider_message_id))


async def mock_messages_for(session: AsyncSession, key: str) -> MockNotifyMessage | None:
    """The simulated provider's record of one key (tests, the dev router)."""
    row: MockNotifyMessage | None = await session.scalar(
        select(MockNotifyMessage).where(MockNotifyMessage.idempotency_key == key)
    )
    return row


class InboxProvider:
    """in_app: the delivery row is the inbox entry; "sending" it is recording that it is there."""

    name = INBOX

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        return ProviderReceipt(self.name, key)


class NoProvider:
    """No provider for this channel (the cloud family until real adapters exist): skipped and logged, masked."""

    name = "none"

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        raise NoProviderError(channel.value)


# ---------------------------------------------------------------------------------------------- the guard
class GuardedProvider:
    """
    PATTERN:      Bulkhead + Circuit Breaker + Timeout around the port (a Proxy with the same interface), ONE PER
                  CHANNEL per process.
    WHY:          A slow SMS vendor must not delay email: each channel has its own consumer group (its own Kafka
                  loop), and here its own slots (NOTIFICATION_MAX_IN_FLIGHT, waited for at most one send timeout),
                  its own breaker (NOTIFICATION_BREAKER_FAILURES -> fail fast for NOTIFICATION_BREAKER_RESET_S) and a
                  per-call timeout (NOTIFICATION_SEND_TIMEOUT_S). The direct OTP path uses the same guard, so a dead
                  SMS vendor answers an OTP request in milliseconds instead of hanging it.
    HOW TO EXTEND: build through notification_providers(container); never share one guard between channels.
    USED BY:      notifications.senders (BaseNotificationSender.send).
    """

    def __init__(self, inner: ChannelProvider, channel: Channel, settings: Settings) -> None:
        self.inner = inner
        self.channel = channel
        self.name = inner.name
        self.timeout_s = settings.NOTIFICATION_SEND_TIMEOUT_S
        self.slots = asyncio.Semaphore(settings.NOTIFICATION_MAX_IN_FLIGHT)
        self.breaker = CircuitBreaker(
            f"notify.{channel.value}",
            failure_threshold=settings.NOTIFICATION_BREAKER_FAILURES,
            reset_after_s=settings.NOTIFICATION_BREAKER_RESET_S,
        )

    async def deliver(self, channel: Channel, destination: str, content: Rendered, key: str) -> ProviderReceipt:
        # SAFETY: the span names the channel and provider only: never the destination or the body
        with tracer.start_as_current_span(
            f"notify.{channel.value}", attributes={"notify.channel": channel.value, "notify.provider": self.name}
        ):
            try:
                self.breaker.before_call()
            except CircuitOpenError as exc:
                raise ProviderNotCalledError(str(exc)) from exc
            try:  # BULKHEAD: a bounded wait for a slot, so a lease (2 x timeout + 5 s) always covers wait + call
                await asyncio.wait_for(self.slots.acquire(), timeout=self.timeout_s)
            except TimeoutError as exc:
                raise ProviderNotCalledError(f"notify.{channel.value}: bulkhead full") from exc
            NOTIFICATION_IN_FLIGHT.labels(channel=channel.value).inc()
            try:
                async with asyncio.timeout(self.timeout_s):
                    receipt = await self.inner.deliver(channel, destination, content, key)
            except (ProviderRejectedError, NoProviderError):
                self.breaker.record_success()  # an answer: the provider is up
                raise
            except (TimeoutError, ProviderUnavailableError, OSError) as exc:
                self.breaker.record_failure()
                log.warning("notification.provider_unavailable", channel=channel.value, provider=self.name,
                            error=type(exc).__name__)  # fmt: skip
                raise ProviderUnavailableError(f"{self.name}.{channel.value}: {type(exc).__name__}") from exc
            finally:
                self.slots.release()
                NOTIFICATION_IN_FLIGHT.labels(channel=channel.value).dec()
            self.breaker.record_success()
            return receipt


class NotificationProviders:
    """The process's guarded providers, one per channel (built once; closed with the container)."""

    def __init__(self, raw: dict[Channel, ChannelProvider], settings: Settings) -> None:
        self.raw = raw
        self.guarded = {channel: GuardedProvider(p, channel, settings) for channel, p in raw.items()}

    def for_channel(self, channel: Channel) -> GuardedProvider:
        return self.guarded[channel]

    async def aclose(self) -> None:
        closed: set[int] = set()
        for provider in self.raw.values():
            close = getattr(provider, "aclose", None)
            if close is not None and id(provider) not in closed:
                closed.add(id(provider))
                await close()


def build_providers(settings: Settings, redis: Redis) -> NotificationProviders:
    """A NEW set for the infrastructure family in force. The caller owns it: `await providers.aclose()`."""
    from app.infra.factory import infra_factory  # noqa: PLC0415 - the factory imports this module

    return NotificationProviders(infra_factory(settings).notification_providers(redis), settings)


def notification_providers(container: Any) -> NotificationProviders:
    """The process's providers (created on first use, then reused: one bulkhead + breaker per channel per process)."""
    providers: NotificationProviders | None = getattr(container, "notification_providers", None)
    if providers is None:
        providers = build_providers(container.settings, container.redis)
        container.notification_providers = providers
    return providers
