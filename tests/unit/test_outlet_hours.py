"""Open-now rules: manual switch, status, windows (incl. overnight), holidays, timezones."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from app.modules.outlets.hours import Window, is_open_now

IST = "Asia/Kolkata"  # UTC+5:30
# 2026-10-05 is a Monday (weekday 0).
LUNCH = Window(0, time(11, 0), time(15, 0))
LATE = Window(0, time(18, 0), time(2, 0))  # Monday 18:00 -> Tuesday 02:00


def _open(
    local_h: int,
    local_m: int = 0,
    *,
    day: int = 5,
    windows: list[Window] | None = None,
    holidays: list[date] | None = None,
    manual: bool = True,
    active: bool = True,
) -> bool:
    # local IST -> UTC
    minutes = local_h * 60 + local_m - 330
    d = day + (minutes // (24 * 60))
    minutes %= 24 * 60
    now = datetime(2026, 10, d, minutes // 60, minutes % 60, tzinfo=UTC)
    return is_open_now(
        now_utc=now,
        timezone=IST,
        manual_open=manual,
        active=active,
        windows=windows if windows is not None else [LUNCH, LATE],
        holidays=holidays or [],
    )


@pytest.mark.parametrize(("hour", "expected"), [(10, False), (11, True), (14, True), (15, False), (19, True)])
def test_monday_windows(hour: int, expected: bool) -> None:
    assert _open(hour) is expected


def test_overnight_window_continues_into_tuesday() -> None:
    assert _open(1, 30, day=6) is True  # Tuesday 01:30 local, Monday's late window
    assert _open(2, 0, day=6) is False


def test_manual_switch_status_and_holidays() -> None:
    assert _open(12, manual=False) is False
    assert _open(12, active=False) is False
    assert _open(12, holidays=[date(2026, 10, 5)]) is False
    # holiday on Monday also kills Monday's overnight tail on Tuesday morning
    assert _open(1, 0, day=6, holidays=[date(2026, 10, 5)]) is False
    # a holiday TODAY (Tuesday) closes the outlet even inside Monday's overnight tail
    assert _open(1, 0, day=6, holidays=[date(2026, 10, 6)]) is False
