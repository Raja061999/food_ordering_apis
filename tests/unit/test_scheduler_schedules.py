"""Schedules are pure and deterministic: every replica computes the same slot ids; jitter stays within +-10 %;
daily times are UTC; missed slots between two runs are counted, not replayed. The dedupe invariant decision uses the
broker's retention + segment lifetime and fails closed on infinite retention."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.retention.invariant import CLEANER_MARGIN_MS, DAY_MS, evaluate, record_lifetime_ms
from app.scheduler.schedules import DailyAt, Every, Slot, missed_between

NOW = datetime(2026, 10, 18, 9, 0, 7, tzinfo=UTC)
moments = st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2035, 1, 1), timezones=st.just(UTC))


@given(moments)
def test_every_latest_is_due_deterministic_and_within_jitter(now: datetime) -> None:
    schedule = Every(timedelta(minutes=5), jitter=0.1)
    slot = schedule.latest("media.reap_processing", now)
    assert slot == Every(timedelta(minutes=5), jitter=0.1).latest("media.reap_processing", now)  # any replica
    assert slot.scheduled_for <= now
    nominal = datetime(1970, 1, 1, tzinfo=UTC) + slot.index * timedelta(minutes=5)
    assert abs(slot.scheduled_for - nominal) <= timedelta(seconds=30)  # +-10 % of 5 min
    assert schedule.index_of(slot.scheduled_for) == slot.index
    nxt = schedule.at("media.reap_processing", slot.index + 1)
    assert nxt.scheduled_for > now  # it IS the latest due slot


def test_jitter_differs_per_job_and_per_slot() -> None:
    schedule = Every(timedelta(hours=1))
    offsets = {schedule.at(job, k).scheduled_for.minute for job in ("a", "b", "c") for k in range(10)}
    assert len(offsets) > 3  # spread, not every job at :00
    assert Every(timedelta(hours=1), jitter=0).at("a", 7).scheduled_for.minute == 0


def test_daily_at_is_utc_and_rejects_zones() -> None:
    daily = DailyAt(time(3, 30))
    assert daily.latest("x", NOW).scheduled_for == datetime(2026, 10, 18, 3, 30, tzinfo=UTC)
    early = datetime(2026, 10, 18, 3, 29, tzinfo=UTC)
    assert daily.latest("x", early).scheduled_for == datetime(2026, 10, 17, 3, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match="UTC"):
        DailyAt(time(3, 30, tzinfo=UTC))


def test_missed_between_counts_the_gap_only() -> None:
    schedule = Every(timedelta(minutes=5), jitter=0)
    current = schedule.latest("j", NOW)
    previous = schedule.at("j", current.index - 4).scheduled_for
    assert missed_between(schedule, previous, current) == 3
    assert missed_between(schedule, schedule.at("j", current.index - 1).scheduled_for, current) == 0
    assert missed_between(schedule, None, current) == 0
    daily = DailyAt(time(3, 30))
    today = daily.latest("d", NOW)
    assert missed_between(daily, today.scheduled_for - timedelta(days=3), today) == 2
    assert isinstance(today, Slot)


def test_invalid_every() -> None:
    with pytest.raises(ValueError, match="interval"):
        Every(timedelta(milliseconds=10))
    with pytest.raises(ValueError, match="jitter"):
        Every(timedelta(minutes=1), jitter=0.9)


# ----------------------------------------------------------------------------------------- dedupe invariant
def test_record_lifetime_includes_the_open_segment() -> None:
    assert record_lifetime_ms({"retention.ms": str(14 * DAY_MS), "segment.ms": str(7 * DAY_MS)}) == (
        21 * DAY_MS + CLEANER_MARGIN_MS
    )
    assert record_lifetime_ms({"retention.ms": "-1"}) is None  # infinite


def test_invariant_decisions() -> None:
    window = 30 * DAY_MS
    ok = evaluate(window, {"a": 21 * DAY_MS, "b": 14 * DAY_MS})
    assert ok.ok and ok.topic == "a" and ok.reason == "ok"
    bad = evaluate(window, {"a": 21 * DAY_MS, "dlq": 31 * DAY_MS})
    assert not bad.ok and bad.topic == "dlq" and bad.reason == "invariant"
    infinite = evaluate(window, {"a": 1, "forever": None})
    assert not infinite.ok and infinite.reason == "infinite_retention"
    assert evaluate(window, {}).ok  # no topics yet: nothing can be redelivered
