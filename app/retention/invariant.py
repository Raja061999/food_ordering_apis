"""
PURPOSE:    The dedupe invariant, checked against the BROKER (not against config values) before any prune of
            processed_events, consumer_offsets_by_aggregate, dead_letters or dlq_replays:

                DEDUPE_RETENTION_DAYS  >=  the longest time any record can still be (re)delivered

            A record can be redelivered (crash before commit, retry tier, DLQ replay) as long as the broker still has
            it. Kafka deletes whole SEGMENTS: a record lives until its segment is closed (segment.ms, or segment.bytes
            earlier) and then retention.ms past the segment's newest record, plus the cleaner's check interval. The
            bound used here is therefore retention.ms + segment.ms + 5 min, per topic, read with describe_configs.
LAYER:      retention
DEPENDS ON: aiokafka admin client, common.static_data.kafka_topics, core.metrics
USED BY:    retention.policies (guarded policies), scripts/prune.py, workers.scheduler, tests

Fail CLOSED: Kafka unreachable, a topic with infinite retention (-1), or a lifetime longer than the dedupe window ->
refuse to prune (retention_refused_total) and set retention_dedupe_invariant_ok = 0 (alert).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from aiokafka.admin import AIOKafkaAdminClient
from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType

from app.common.static_data.kafka_topics import all_topic_names
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.metrics import KAFKA_MAX_RECORD_LIFETIME, RETENTION_DEDUPE_WINDOW, RETENTION_INVARIANT_OK

log = get_logger()

DAY_MS = 86_400_000
CLEANER_MARGIN_MS = 5 * 60 * 1000  # log.retention.check.interval.ms default
DEFAULT_SEGMENT_MS = 7 * DAY_MS  # broker default log.roll.ms when the topic does not override it


@dataclass(frozen=True, slots=True)
class InvariantResult:
    ok: bool
    dedupe_window_ms: int
    longest_lifetime_ms: int | None  # None = unknown (Kafka unreachable) or infinite
    topic: str | None  # the topic with the longest lifetime
    reason: str  # "ok" | "invariant" | "infinite_retention" | "kafka_unreachable"

    def describe(self) -> str:
        if self.ok:
            return f"ok: dedupe {self.dedupe_window_ms // DAY_MS} d >= longest lifetime {self._days()} ({self.topic})"
        return f"refused ({self.reason}): dedupe {self.dedupe_window_ms // DAY_MS} d vs {self._days()} ({self.topic})"

    def _days(self) -> str:
        return "unknown" if self.longest_lifetime_ms is None else f"{self.longest_lifetime_ms / DAY_MS:.2f} d"


def record_lifetime_ms(entries: dict[str, str]) -> int | None:
    """Max lifetime of a record of one topic from its configs; None = infinite (retention.ms = -1)."""
    retention = int(entries.get("retention.ms", "-1"))
    if retention < 0:
        return None
    segment = int(entries.get("segment.ms", str(DEFAULT_SEGMENT_MS)))
    return retention + segment + CLEANER_MARGIN_MS


async def topic_lifetimes(admin: AIOKafkaAdminClient, names: Iterable[str]) -> dict[str, int | None]:
    """{topic: lifetime ms or None (infinite)} for every EXISTING topic of `names` (a missing topic holds nothing)."""
    existing = set(await admin.list_topics())
    present = sorted(t for t in set(names) if t in existing)
    if not present:
        return {}
    lifetimes: dict[str, int | None] = {}
    for response in await admin.describe_configs([ConfigResource(ConfigResourceType.TOPIC, t) for t in present]):
        for resource in response.to_object()["resources"]:
            entries = {e["config_names"]: e["config_value"] for e in resource["config_entries"]}
            lifetimes[resource["resource_name"]] = record_lifetime_ms(entries)
    return lifetimes


def evaluate(dedupe_window_ms: int, lifetimes: dict[str, int | None]) -> InvariantResult:
    """Pure decision from the broker's numbers (unit-tested)."""
    infinite = sorted(t for t, ms in lifetimes.items() if ms is None)
    if infinite:
        return InvariantResult(False, dedupe_window_ms, None, infinite[0], "infinite_retention")
    if not lifetimes:
        return InvariantResult(True, dedupe_window_ms, 0, None, "ok")
    topic, longest = max(((t, ms) for t, ms in lifetimes.items() if ms is not None), key=lambda item: item[1])
    ok = dedupe_window_ms >= longest
    return InvariantResult(ok, dedupe_window_ms, longest, topic, "ok" if ok else "invariant")


async def check_dedupe_invariant(settings: Settings, *, names: Iterable[str] | None = None) -> InvariantResult:
    """Read every registry topic's ACTUAL configs from the broker and decide; sets the invariant gauges."""
    window = settings.DEDUPE_RETENTION_DAYS * DAY_MS
    RETENTION_DEDUPE_WINDOW.set(window / 1000)
    admin = AIOKafkaAdminClient(
        bootstrap_servers=settings.KAFKA_BOOTSTRAP_SERVERS, client_id="retention-invariant", request_timeout_ms=10_000
    )
    try:
        await admin.start()
        lifetimes = await topic_lifetimes(admin, names if names is not None else all_topic_names())
    except Exception as exc:  # noqa: BLE001 - any Kafka failure: fail closed
        log.warning("retention.invariant.kafka_unreachable", error=type(exc).__name__)
        RETENTION_INVARIANT_OK.set(0)
        return InvariantResult(False, window, None, None, "kafka_unreachable")
    finally:
        await admin.close()
    result = evaluate(window, lifetimes)
    RETENTION_INVARIANT_OK.set(1 if result.ok else 0)
    if result.longest_lifetime_ms is not None:
        KAFKA_MAX_RECORD_LIFETIME.set(result.longest_lifetime_ms / 1000)
    if not result.ok:
        log.error("retention.invariant.violated", detail=result.describe())
    return result
