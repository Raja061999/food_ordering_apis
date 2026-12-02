"""
PURPOSE:    The SIMULATED notification provider's switches, for dev / test / demos / chaos (10a-1, ADR 0048):
              PUT /debug/mock-notify/control   per channel: outage (`down`), `latency_ms`, refusals (`reject`)
            Every switch changes the PROVIDER's behaviour only; the pipeline learns it the way it would from a real
            provider (timeouts, breaker, retry tiers, a refusal code).
LAYER:      modules / notifications (HTTP, dev only)
DEPENDS ON: notifications.models (mock_notify_control)
USED BY:    app.api.dev_tools.register_dev_tools (ONLY dev / test AND NOTIFICATION_PROVIDER=mock)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert

from app.common.static_data.notification_templates import Channel
from app.core.responses import ok
from app.modules.notifications.models import MockNotifyControl

router = APIRouter(prefix="/debug/mock-notify", tags=["Dev - Mock notification provider"])


class NotifyControlBody(BaseModel):
    channel: Channel = Field(description="The channel whose simulated provider misbehaves", examples=["sms"])
    down: bool = Field(default=False, description="Every call fails (an outage): retried, then the DLQ")
    latency_ms: int = Field(
        default=0,
        ge=0,
        le=60_000,
        description="The message is accepted, then answered this late (past the send timeout: a lost answer)",
    )
    reject: bool = Field(default=False, description="Every message refused (MOCK_REJECTED): FAILED, never retried")


@router.put("/control", summary="Mock notification provider: switches", operation_id="dev_mock_notify_control")
async def control(body: NotifyControlBody, request: Request) -> dict[str, Any]:
    """Kill, slow or make one channel's simulated provider refuse, for demos and chaos tests."""
    values = body.model_dump(mode="json")
    async with request.state.container.session_factory() as session, session.begin():
        await session.execute(
            insert(MockNotifyControl)
            .values(**values)
            .on_conflict_do_update(index_elements=["channel"], set_={k: v for k, v in values.items() if k != "channel"})
        )
    return ok(values)
