"""
PURPOSE:    ONE guarded PaymentGateway per process (the breaker must see every call of the process to be useful),
            kept on the container and built lazily so core never imports this feature module.
LAYER:      modules / payments (composition)
DEPENDS ON: payments.gateway, infra.factory (6a: the adapter family)
USED BY:    checkout.facade / states (via StepContext), payments.service, workers.payments_worker, scheduler jobs
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.payments.gateway import GuardedGateway, PaymentGatewayUnavailableError


class DisabledGateway:
    """PAYMENT_GATEWAY=disabled: no provider; ONLINE is refused before it gets here (refunds wait, alerted)."""

    name = "disabled"

    async def create_intent(self, key: str, amount_paise: int) -> Any:
        raise PaymentGatewayUnavailableError("no payment gateway configured")

    async def status(self, ref: str) -> Any:
        raise PaymentGatewayUnavailableError("no payment gateway configured")

    async def void(self, ref: str) -> Any:
        raise PaymentGatewayUnavailableError("no payment gateway configured")

    async def refund(self, key: str, ref: str, amount_paise: int) -> Any:
        raise PaymentGatewayUnavailableError("no payment gateway configured")

    async def refund_status(self, ref: str, refund_ref: str) -> Any:
        raise PaymentGatewayUnavailableError("no payment gateway configured")


def build_gateway(settings: Settings, session_factory: Any = None) -> GuardedGateway:
    """A NEW guarded gateway of the infrastructure family in force (6a: InfraFactory). The caller owns it:
    `await gw.aclose()`. `session_factory` is unused since the mock owns its pool (kept for call sites)."""
    from app.infra.factory import infra_factory  # noqa: PLC0415 - the factory imports DisabledGateway from here

    return infra_factory(settings).payment_gateway()


def payment_gateway(container: Any) -> GuardedGateway:
    """The process's gateway (created on first use, then reused: one breaker per process and provider)."""
    gateway: GuardedGateway | None = getattr(container, "payment_gateway", None)
    if gateway is None:
        gateway = build_gateway(container.settings, container.session_factory)
        container.payment_gateway = gateway
    return gateway
