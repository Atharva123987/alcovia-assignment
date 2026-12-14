"""Quiet hours: no reminder/nudge is ever sent inside the window; one that falls due inside it is pushed to
the window's end, never skipped. Every reminder/nudge scheduler must go through `next_allowed_time`.

The window is `quiet_start`..`quiet_end` (IST wall clock, "HH:MM"), start inclusive, end exclusive:
exactly quiet_start is quiet, exactly quiet_end is allowed. It may cross midnight (20:00-08:00) or not (13:00-15:00).
Pure functions: all maths via zoneinfo Asia/Kolkata (timeutil), never the server's local time.
Input must be tz-aware (naive raises ValueError); the result is always a UTC-aware instant."""
from datetime import datetime, time, timedelta

from ..core import timeutil
from .settings import get_settings


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def is_quiet(instant: datetime, settings: dict | None = None) -> bool:
    cfg = settings or get_settings()
    start, end = _hhmm(cfg["quiet_start"]), _hhmm(cfg["quiet_end"])
    t = timeutil.to_ist(instant).timetz().replace(tzinfo=None)
    return start <= t < end if start < end else (t >= start or t < end)


def next_allowed_time(instant: datetime, settings: dict | None = None) -> datetime:
    """`instant` if sending is allowed then, else the next quiet_end (today or tomorrow, IST). Never earlier than `instant`."""
    cfg = settings or get_settings()
    ist = timeutil.to_ist(instant)             # raises ValueError for naive input
    if not is_quiet(instant, cfg):
        return instant.astimezone(timeutil.UTC)
    end = _hhmm(cfg["quiet_end"])
    target = ist.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if target <= ist:                           # end already passed today (e.g. 22:00 -> 08:00 tomorrow)
        target += timedelta(days=1)             # IST has no DST, so +1 day is exactly the next wall-clock day
    return target.astimezone(timeutil.UTC)
