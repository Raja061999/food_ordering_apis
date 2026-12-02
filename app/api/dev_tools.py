"""
PURPOSE:    Dev/test-only tools mounted at the neutral /debug prefix (not under either API surface):
            GET /debug/otp-mailbox reads the last message the MOCK notification provider "sent" to a destination,
            so developers and curl walkthroughs can complete OTP flows without a real SMS/email gateway.
LAYER:      api (root app)
DEPENDS ON: modules.notifications.senders (dev mailbox key), Redis
USED BY:    app.main (registered ONLY when ENV is dev/test AND NOTIFICATION_PROVIDER=mock)

SAFETY: the mailbox holds plaintext OTPs for DEV_MAILBOX_TTL_S (10 min) in Redis. That is why this exists only in
dev/test with the mock provider, and prod settings refuse to start with the mock provider at all. The otp_codes
table always stores only HMACs.
"""

from __future__ import annotations

from typing import Annotated, Any

import orjson
from fastapi import APIRouter, FastAPI, Query, Request
from pydantic import BaseModel, Field

from app.common.static_data.checkout import InfraFamily, PaymentGatewayName
from app.common.static_data.notification_templates import Channel
from app.core.config import Environment, NotificationProvider, Settings
from app.core.container import AppContainer
from app.core.exceptions import NotFoundError
from app.core.responses import Envelope, ok
from app.modules.notifications.senders import dev_mailbox_key

router = APIRouter(prefix="/debug", tags=["Dev - Tools"])


class MailboxMessage(BaseModel):
    """Last mock-delivered message for a destination."""

    id: str = Field(examples=["mock-01a0f7..."])
    body: str = Field(examples=["482913 is your verification code. Valid for 5 min."])
    sent_at: str


@router.get(
    "/otp-mailbox",
    summary="Read the dev mailbox (mock provider only)",
    description=(
        "Returns the last SMS/email the MOCK provider stored for `destination` (10-minute TTL).\n\n"
        "**Who can call:** anyone, but the route only exists when ENV is dev/test and NOTIFICATION_PROVIDER=mock.\n\n"
        "**Never available in production** (startup fails with the mock provider in prod)."
    ),
    operation_id="dev_otp_mailbox",
    response_model=Envelope[MailboxMessage],
)
async def otp_mailbox(
    request: Request,
    destination: Annotated[str, Query(min_length=3, max_length=254, examples=["+919876543201"])],
    channel: Annotated[Channel, Query()] = Channel.SMS,
) -> dict[str, Any]:
    """Peek at the dev mailbox."""
    container: AppContainer = request.state.container
    raw = await container.redis.get(
        dev_mailbox_key(
            container.settings,
            channel,
            destination.strip().lower() if channel is Channel.EMAIL else destination.strip(),
        )
    )
    if raw is None:
        raise NotFoundError("No message for this destination in the last 10 minutes")
    return ok(orjson.loads(raw))


def dev_tools_enabled(settings: Settings) -> bool:
    """RULE: dev/test environment AND the mock provider, both required."""
    return settings.ENV in (Environment.DEV, Environment.TEST) and (
        settings.NOTIFICATION_PROVIDER is NotificationProvider.MOCK
    )


def register_dev_tools(app: FastAPI, settings: Settings) -> None:
    """Mount /debug/* when allowed; otherwise the paths simply do not exist (404)."""
    if dev_tools_enabled(settings):
        app.include_router(router)
        # 10a-1: the simulated notification provider's switches (same gate: dev / test AND the mock provider)
        from app.modules.notifications.dev_router import router as mock_notify_router  # noqa: PLC0415

        app.include_router(mock_notify_router)
    if settings.ENV in (Environment.DEV, Environment.TEST) and settings.PAYMENT_GATEWAY is PaymentGatewayName.MOCK:
        # 5b-2: the mock provider's hosted page + notification (prod settings refuse PAYMENT_GATEWAY=mock)
        from app.modules.payments.dev_router import router as mock_gateway_router  # noqa: PLC0415

        app.include_router(mock_gateway_router)
    if settings.ENV in (Environment.DEV, Environment.TEST) and settings.infra_family is InfraFamily.LOCAL:
        # 9c-2b-2: the simulated payout bank's switches (the cloud family has no simulated bank)
        from app.modules.delivery.bank_dev_router import router as mock_bank_router  # noqa: PLC0415

        app.include_router(mock_bank_router)
