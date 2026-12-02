"""
PURPOSE:    InfraFactory (Abstract Factory, SPEC 1A item 3): builds a FAMILY of infrastructure adapters that must match
            each other: payment gateway + SMS sender + email sender + object storage. Chosen by INFRA_FAMILY (unset:
            cloud in prod, local elsewhere); Settings refuses a gateway that is not in the family.
              local: MockGateway (own pool) | disabled | Razorpay TEST mode (rzp_test_ keys), the SIMULATED
                     notification provider for SMS / email / push / WhatsApp (NOTIFICATION_PROVIDER=mock; 10a-1: own
                     pool + switches + the dev mailbox), S3 API on SeaweedFS
              cloud: RazorpayGateway | disabled, no notification provider yet (NoProvider: every SMS / email / push /
                     WhatsApp is SKIPPED with reason NO_PROVIDER, on the record; real adapters are a later step),
                     AWS S3. Both families deliver in_app messages to the inbox (no external provider).
            9c-2b-2, the rider payout bank: local = the simulated MockBank (own pool); cloud = DisabledBank (no real
            bank: payments are simulated only).
            Every gateway / bank comes wrapped in GuardedGateway / GuardedBank (breaker + timeout).
LAYER:      infra (composition: may import feature modules; core never imports this)
DEPENDS ON: payments (gateway, razorpay), delivery.bank, notifications.providers, core.storage, core.resilience
USED BY:    payments.dependencies.build_gateway (one guarded gateway per process), delivery.bank.build_bank,
            notifications.providers.build_providers (one guarded provider per channel per process), tests

NOTE: the AppContainer (core) builds its storage adapter itself (core must not import feature modules); both
families use the same S3StorageProvider (endpoint / bucket from settings), pinned by a unit test against storage().
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from redis.asyncio import Redis

from app.common.static_data.checkout import InfraFamily, PaymentGatewayName
from app.common.static_data.notification_templates import Channel
from app.core.config import NotificationProvider, Settings
from app.core.resilience import CircuitBreaker
from app.core.storage import S3StorageProvider, StorageProvider
from app.modules.delivery.bank import DisabledBank, GuardedBank, MockBank, PayoutBank
from app.modules.notifications.providers import ChannelProvider, InboxProvider, MockNotifyProvider, NoProvider
from app.modules.payments.gateway import GuardedGateway, MockGateway, PaymentGateway
from app.modules.payments.razorpay import RazorpayGateway


class InfraFactory(ABC):
    """
    PATTERN:      Abstract Factory.
    WHY:          The adapters of one environment belong together: a mock payment provider next to a real SMS
                  gateway (or Razorpay next to the dev mailbox) mixes test and live side effects. One factory per
                  family makes the combination a single decision (INFRA_FAMILY) instead of four settings that can
                  disagree, and callers ask the factory, never a concrete adapter.
    HOW TO EXTEND: a new adapter kind = an abstract method here + one implementation per family; a new provider in
                  a family = a branch inside that family's method (and its PaymentGatewayName in FAMILY_GATEWAYS).
    USED BY:      infra_factory(settings) -> payments.dependencies, notifications.senders
    """

    family: InfraFamily

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def payment_gateway(self) -> GuardedGateway:
        """A NEW guarded gateway (own breaker; the caller owns it: `await gw.aclose()`)."""
        s = self.settings
        inner = self._gateway()
        breaker = CircuitBreaker(
            f"payment-{inner.name}",
            failure_threshold=s.PAYMENT_BREAKER_FAILURES,
            reset_after_s=s.PAYMENT_BREAKER_RESET_S,
        )
        return GuardedGateway(inner, breaker, s.PAYMENT_GATEWAY_TIMEOUT_S)

    @abstractmethod
    def _gateway(self) -> PaymentGateway: ...

    def payout_bank(self) -> GuardedBank:
        """9c-2b-2: a NEW guarded payout bank (own breaker; the caller owns it: `await bank.aclose()`)."""
        s = self.settings
        inner = self._bank()
        breaker = CircuitBreaker(
            f"payout-bank-{inner.name}",
            failure_threshold=s.PAYOUT_BANK_BREAKER_FAILURES,
            reset_after_s=s.PAYOUT_BANK_BREAKER_RESET_S,
        )
        return GuardedBank(inner, breaker, s.PAYOUT_BANK_TIMEOUT_S)

    @abstractmethod
    def _bank(self) -> PayoutBank: ...

    @abstractmethod
    def notification_providers(self, redis: Redis) -> dict[Channel, ChannelProvider]:
        """10a-1: one RAW provider per channel (notifications.providers wraps each in its own guard)."""

    def storage(self) -> StorageProvider:
        """Both families speak the S3 API (SeaweedFS locally, AWS S3 in the cloud): one adapter, configured."""
        return S3StorageProvider(self.settings)


def _razorpay(s: Settings) -> RazorpayGateway:
    assert s.RAZORPAY_KEY_ID and s.RAZORPAY_KEY_SECRET  # noqa: S101 - Settings validated them
    return RazorpayGateway(
        s.RAZORPAY_API_BASE,
        s.RAZORPAY_KEY_ID,
        s.RAZORPAY_KEY_SECRET.get_secret_value(),
        s.RAZORPAY_CHECKOUT_URL,
        timeout_s=s.PAYMENT_GATEWAY_TIMEOUT_S,
    )


class LocalInfraFactory(InfraFactory):
    family = InfraFamily.LOCAL

    def _gateway(self) -> PaymentGateway:
        s = self.settings
        if s.PAYMENT_GATEWAY is PaymentGatewayName.MOCK:
            return MockGateway.standalone(
                s.DATABASE_URL.get_secret_value(), s.MOCK_GATEWAY_PAY_URL, s.MOCK_GATEWAY_POOL_SIZE
            )
        if s.PAYMENT_GATEWAY is PaymentGatewayName.RAZORPAY:
            return _razorpay(s)  # TEST-mode keys only (Settings refuses live keys here): Razorpay's sandbox
        from app.modules.payments.dependencies import DisabledGateway  # noqa: PLC0415 - dependencies imports this

        return DisabledGateway()

    def _bank(self) -> PayoutBank:
        # the SIMULATED bank (payments are simulated only); its own pool, like the external system it imitates
        s = self.settings
        return MockBank.standalone(s.DATABASE_URL.get_secret_value(), s.MOCK_BANK_POOL_SIZE)

    def notification_providers(self, redis: Redis) -> dict[Channel, ChannelProvider]:
        external: ChannelProvider = NoProvider()
        if self.settings.NOTIFICATION_PROVIDER is NotificationProvider.MOCK:
            external = MockNotifyProvider.standalone(redis, self.settings)  # ONE pool shared by the four channels
        return {**{c: external for c in Channel if c is not Channel.IN_APP}, Channel.IN_APP: InboxProvider()}


class CloudInfraFactory(InfraFactory):
    family = InfraFamily.CLOUD

    def _gateway(self) -> PaymentGateway:
        s = self.settings
        if s.PAYMENT_GATEWAY is PaymentGatewayName.RAZORPAY:
            return _razorpay(s)
        from app.modules.payments.dependencies import DisabledGateway  # noqa: PLC0415 - dependencies imports this

        return DisabledGateway()

    def _bank(self) -> PayoutBank:
        # 9c-2b-2: no real bank yet (payments are simulated only): approved payouts wait, alerted (RiderPayoutStuck)
        return DisabledBank()

    def notification_providers(self, redis: Redis) -> dict[Channel, ChannelProvider]:
        # No real SMS / email / push / WhatsApp adapter yet (notifications are simulated, like payments): every such
        # message is SKIPPED (NO_PROVIDER) and logged masked; in_app needs no provider
        return {**{c: NoProvider() for c in Channel if c is not Channel.IN_APP}, Channel.IN_APP: InboxProvider()}


FAMILIES: dict[InfraFamily, type[InfraFactory]] = {
    InfraFamily.LOCAL: LocalInfraFactory,
    InfraFamily.CLOUD: CloudInfraFactory,
}


def infra_factory(settings: Settings) -> InfraFactory:
    """The family in force for these settings."""
    return FAMILIES[settings.infra_family](settings)
