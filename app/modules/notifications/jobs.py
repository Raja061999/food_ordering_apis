"""
PURPOSE:    The notification pipeline's watch (Phase 10a-1, ADR 0048): deliveries still QUEUED / SENDING well after
            they were asked for, per channel -> gauge notification_deliveries_stuck (alert NotificationsStuck).
LAYER:      modules / notifications (job)
DEPENDS ON: notifications.models, core.metrics
USED BY:    scheduler.registry (notifications.stuck_check, every 5 minutes)

WHY ONLY A GAUGE: nothing here re-sends. A QUEUED row's command is in the outbox or in Kafka (the publisher or the
channel's group is behind or down: the cure is there, and Kafka redelivers when it is back); a SENDING row is
re-claimed by its redelivered command after the lease. A command that ran out of retries left its row FAILED
(RETRIES_EXHAUSTED) and sits in the DLQ for a replay. Stuck rows are therefore a SYMPTOM to alert on.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.notification_templates import Channel
from app.core.metrics import NOTIFICATION_DELIVERIES_STUCK

# PERF: ix_notification_deliveries_open (channel, created_at) WHERE state IN ('QUEUED', 'SENDING'): open rows only
STUCK = text("""
SELECT channel, count(*) AS n FROM notification_deliveries
WHERE state IN ('QUEUED', 'SENDING') AND created_at < now() - make_interval(mins => :m)
GROUP BY channel
""")


async def stuck_check(factory: async_sessionmaker[AsyncSession], minutes: int) -> dict[str, Any]:
    """Count stuck deliveries per channel and set the gauge (0 for a channel with none)."""
    async with factory() as session:
        rows = {r.channel: int(r.n) for r in (await session.execute(STUCK, {"m": minutes})).all()}
    for channel in Channel:
        NOTIFICATION_DELIVERIES_STUCK.labels(channel=channel.value).set(rows.get(channel.value, 0))
    return {"stuck": rows}
