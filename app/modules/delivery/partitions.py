"""
PURPOSE:    Partition maintenance of rider_locations (9b-1, ADR 0041): keep the previous, current and next
            RIDER_LOCATION_PARTITIONS_AHEAD months created, drop months that ended before RIDER_LOCATION_RETENTION_DAYS,
            and publish how many future months exist (gauge rider_location_partitions_ahead; alert below 1). The
            partition logic itself is the SQL functions of migration 0044 (one definition for the migration and
            this job).
LAYER:      modules / delivery (ops)
DEPENDS ON: the SQL functions rider_location_partitions_ensure / _drop, core.metrics
USED BY:    scheduler job `delivery.location_partitions` (registry), tests
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import RIDER_LOCATION_PARTITIONS_AHEAD_GAUGE

log = get_logger()

_AHEAD = text("""
SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = 'rider_locations'::regclass
  AND c.relname > 'rider_locations_' || to_char(now() AT TIME ZONE 'UTC', '"y"YYYY"m"MM')
""")


@dataclass(frozen=True, slots=True)
class PartitionRun:
    created: int
    dropped: int
    months_ahead: int


async def maintain_location_partitions(factory: async_sessionmaker[AsyncSession], settings: Settings) -> PartitionRun:
    async with factory() as session, session.begin():
        created = int(
            await session.scalar(
                text("SELECT rider_location_partitions_ensure(:n)"), {"n": settings.RIDER_LOCATION_PARTITIONS_AHEAD}
            )
            or 0
        )
        dropped = int(
            await session.scalar(
                text("SELECT rider_location_partitions_drop(:d)"), {"d": settings.RIDER_LOCATION_RETENTION_DAYS}
            )
            or 0
        )
        ahead = int(await session.scalar(_AHEAD) or 0)
    RIDER_LOCATION_PARTITIONS_AHEAD_GAUGE.set(ahead)
    log.info("delivery.location_partitions", created=created, dropped=dropped, months_ahead=ahead)
    return PartitionRun(created, dropped, ahead)
