"""
PURPOSE:    "Is the outlet open now?": manual switch + status + holidays + weekly windows, in the outlet's own
            timezone, with windows that run past midnight.
LAYER:      modules / outlets (domain, pure: no I/O)
DEPENDS ON: stdlib zoneinfo
USED BY:    modules.outlets (customer nearby / serviceability responses), tests
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class Window:
    """One opening window; `closes_at <= opens_at` means it ends the next day."""

    weekday: int  # 0 = Monday
    opens_at: time
    closes_at: time

    @property
    def overnight(self) -> bool:
        return self.closes_at <= self.opens_at


def is_open_now(
    *,
    now_utc: datetime,
    timezone: str,
    manual_open: bool,
    active: bool,
    windows: Iterable[Window],
    holidays: Iterable[date],
) -> bool:
    """
    RULE: open only if ACTIVE, the manual `is_open` switch is on, today (local) is not a holiday, and the local time
    falls inside a window that started today, or inside an overnight window that started yesterday.
    """
    if not (active and manual_open):
        return False
    local = now_utc.astimezone(ZoneInfo(timezone))
    today, now_t = local.date(), local.time()
    if today in set(holidays):
        return False
    weekday, yesterday = local.weekday(), (local.weekday() - 1) % 7
    for w in windows:
        if w.weekday == weekday and (
            (not w.overnight and w.opens_at <= now_t < w.closes_at) or (w.overnight and now_t >= w.opens_at)
        ):
            return True
        if (
            w.weekday == yesterday
            and w.overnight
            and now_t < w.closes_at
            and (today - timedelta(days=1)) not in set(holidays)
        ):
            return True
    return False
