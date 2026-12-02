"""
PURPOSE:    When a job is due: fixed intervals (with deterministic +-10 % jitter) and daily UTC times. Pure functions of
            (job name, schedule, DB time): every scheduler replica computes the SAME `scheduled_for` for a slot, so two
            leaders racing on one slot collide on UNIQUE (job_name, scheduled_for) instead of both running.
LAYER:      scheduler (domain)
DEPENDS ON: stdlib only
USED BY:    scheduler.scheduler, scheduler.jobs (registry), tests/unit/test_scheduler_schedules.py

RULES:
  - All instants are UTC and come from the DATABASE clock (`now` is always clock_timestamp() of Postgres), never the
    app clock: two replicas with skewed clocks still agree on what is due.
  - Interval slots are anchored to the Unix epoch (slot k starts at k * interval), not to process start.
  - Jitter is a hash of (job, k): spreads jobs that share an interval, yet is identical on every replica.
  - Full cron is out of scope (ADR 0016 section 5: how to add it).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)


@dataclass(frozen=True, slots=True)
class Slot:
    """One due instant of a job: `index` (k for intervals, the day number for daily) and its UTC `scheduled_for`."""

    index: int
    scheduled_for: datetime


class Schedule(Protocol):
    """Strategy interface: what is the latest slot at `now`, and how many slots lie strictly between two slots."""

    def latest(self, job: str, now: datetime) -> Slot: ...

    def index_of(self, scheduled_for: datetime) -> int: ...

    def describe(self) -> str: ...


def _ms(value: datetime) -> int:
    return (value - EPOCH) // _MS


def _at_ms(ms: int) -> datetime:
    return EPOCH + timedelta(milliseconds=ms)  # exact: no float round trip


@dataclass(frozen=True, slots=True)
class Every:
    """
    PATTERN:      Strategy (one of the Schedule implementations).
    WHY:          Most maintenance jobs just need "about every N minutes"; an epoch-anchored grid makes the slot id
                  deterministic across replicas and restarts.
    HOW TO EXTEND: tune `jitter` (fraction of the interval, 0..0.5); keep the interval a divisor of a day if humans
                  should be able to predict start times.
    USED BY:      scheduler.jobs.
    """

    interval: timedelta
    jitter: float = 0.1

    def __post_init__(self) -> None:
        if self.interval < timedelta(seconds=1) or not 0 <= self.jitter <= 0.5:
            raise ValueError("interval must be >= 1 s and jitter within 0..0.5")

    @property
    def _interval_ms(self) -> int:
        return self.interval // _MS

    def _offset_ms(self, job: str, k: int) -> int:
        span = int(self._interval_ms * self.jitter)
        if span == 0:
            return 0
        digest = int.from_bytes(hashlib.sha256(f"{job}:{k}".encode()).digest()[:8], "big")
        return digest % (2 * span + 1) - span  # uniform in [-span, +span]

    def at(self, job: str, k: int) -> Slot:
        return Slot(k, _at_ms(k * self._interval_ms + self._offset_ms(job, k)))

    def latest(self, job: str, now: datetime) -> Slot:
        k = _ms(now) // self._interval_ms
        # jitter can move slot k+1 before `now` or slot k after it: look one step either way
        for candidate in (k + 1, k, k - 1):
            slot = self.at(job, candidate)
            if slot.scheduled_for <= now:
                return slot
        return self.at(job, k - 2)  # unreachable with jitter <= 0.5; keeps the type total

    def index_of(self, scheduled_for: datetime) -> int:
        # |offset| <= interval/2, so the nearest grid point is the slot's k
        return round(_ms(scheduled_for) / self._interval_ms)

    def describe(self) -> str:
        return f"every {self.interval} (+-{self.jitter:.0%})"


@dataclass(frozen=True, slots=True)
class DailyAt:
    """
    PATTERN:      Strategy (one of the Schedule implementations).
    WHY:          Heavy, report-style jobs (full recounts) belong at a fixed, explicit off-peak UTC time.
    HOW TO EXTEND: `at` is UTC by design; convert from a local time when declaring the job, never here.
    USED BY:      scheduler.jobs.
    """

    at: time  # UTC, naive (tzinfo is rejected so nobody passes a local zone by accident)

    def __post_init__(self) -> None:
        if self.at.tzinfo is not None:
            raise ValueError("DailyAt.at is UTC: pass a naive time")

    def latest(self, job: str, now: datetime) -> Slot:
        day = (now - EPOCH).days
        today = EPOCH + timedelta(days=day, hours=self.at.hour, minutes=self.at.minute, seconds=self.at.second)
        return Slot(day, today) if today <= now else Slot(day - 1, today - timedelta(days=1))

    def index_of(self, scheduled_for: datetime) -> int:
        return (scheduled_for - EPOCH).days

    def describe(self) -> str:
        return f"daily at {self.at.isoformat()} UTC"


def missed_between(schedule: Schedule, previous: datetime | None, current: Slot) -> int:
    """Slots strictly between the previous recorded slot and `current` (leader gap): never run, only counted."""
    if previous is None:
        return 0
    return max(0, current.index - schedule.index_of(previous) - 1)
