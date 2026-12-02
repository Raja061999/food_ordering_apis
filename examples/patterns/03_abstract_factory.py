"""
PURPOSE:    Standalone demo of the Abstract Factory pattern: one factory builds a whole FAMILY of infrastructure
            adapters (payment gateway + SMS + email + storage) that must match each other. No framework. Run:
                uv run python examples/patterns/03_abstract_factory.py [local|aws]
LAYER:      examples
DEPENDS ON: stdlib only
USED BY:    docs/PATTERNS.md, tests/unit/test_pattern_demos.py.
            Real usage: core InfraFactory chosen by ENV (Phase 6, payments + notifications + storage).
"""

from __future__ import annotations

import sys
from abc import ABC, abstractmethod


# ---------------------------------------------------------------- product interfaces
class PaymentGateway(ABC):
    @abstractmethod
    def charge(self, amount_paise: int) -> str: ...


class SmsProvider(ABC):
    @abstractmethod
    def send(self, phone: str, text: str) -> str: ...


class EmailProvider(ABC):
    @abstractmethod
    def send(self, to: str, subject: str) -> str: ...


class StorageProvider(ABC):
    @abstractmethod
    def presign_put(self, key: str) -> str: ...


# ---------------------------------------------------------------- local family (dev / tests)
class MockGateway(PaymentGateway):
    def charge(self, amount_paise: int) -> str:
        return f"mock_pay_{amount_paise}"


class ConsoleSms(SmsProvider):
    def send(self, phone: str, text: str) -> str:
        return f"console-sms -> {phone}"


class ConsoleEmail(EmailProvider):
    def send(self, to: str, subject: str) -> str:
        return f"console-email -> {to}"


class LocalS3Storage(StorageProvider):
    def presign_put(self, key: str) -> str:
        return f"http://localhost:58333/food/{key}?X-Amz-Signature=dev"


# ---------------------------------------------------------------- aws family (prod)
class RazorpayGateway(PaymentGateway):
    def charge(self, amount_paise: int) -> str:
        return f"pay_rzp_{amount_paise}"


class SnsSms(SmsProvider):
    def send(self, phone: str, text: str) -> str:
        return f"sns -> {phone}"


class SesEmail(EmailProvider):
    def send(self, to: str, subject: str) -> str:
        return f"ses -> {to}"


class S3Storage(StorageProvider):
    def presign_put(self, key: str) -> str:
        return f"https://food-prod.s3.ap-south-1.amazonaws.com/{key}?X-Amz-Signature=prod"


class InfraFactory(ABC):
    """
    PATTERN: Abstract Factory. One interface with a creation method per product; each concrete factory returns
        a consistent family.

    WHY: environments must never mix families (a mock payment gateway with real SES email, or prod S3 from a
        dev laptop). Choosing ONE factory by ENV makes a mixed setup impossible by construction.

    HOW TO EXTEND: new product -> add an abstract method here and implement it in every family.
        New environment -> add a factory subclass and register it in FACTORIES.

    USED BY: this demo; app InfraFactory selected from Settings.ENV (Phase 6).
    """

    @abstractmethod
    def payment_gateway(self) -> PaymentGateway: ...

    @abstractmethod
    def sms(self) -> SmsProvider: ...

    @abstractmethod
    def email(self) -> EmailProvider: ...

    @abstractmethod
    def storage(self) -> StorageProvider: ...


class LocalInfraFactory(InfraFactory):
    def payment_gateway(self) -> PaymentGateway:
        return MockGateway()

    def sms(self) -> SmsProvider:
        return ConsoleSms()

    def email(self) -> EmailProvider:
        return ConsoleEmail()

    def storage(self) -> StorageProvider:
        return LocalS3Storage()


class AwsInfraFactory(InfraFactory):
    def payment_gateway(self) -> PaymentGateway:
        return RazorpayGateway()

    def sms(self) -> SmsProvider:
        return SnsSms()

    def email(self) -> EmailProvider:
        return SesEmail()

    def storage(self) -> StorageProvider:
        return S3Storage()


FACTORIES: dict[str, type[InfraFactory]] = {"local": LocalInfraFactory, "aws": AwsInfraFactory}


def checkout(factory: InfraFactory, amount_paise: int) -> list[str]:
    """Client code: uses the family through interfaces only."""
    return [
        factory.payment_gateway().charge(amount_paise),
        factory.sms().send("+91-98xxxxxx01", "Order placed"),
        factory.email().send("a@example.com", "Your invoice"),
        factory.storage().presign_put("invoice_pdf/2026/10/0192.pdf"),
    ]


if __name__ == "__main__":
    env = sys.argv[1] if len(sys.argv) > 1 else "local"
    for line in checkout(FACTORIES[env](), 45_000):
        print(line)
