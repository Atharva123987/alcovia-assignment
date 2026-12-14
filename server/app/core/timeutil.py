"""The ONE clock and IST helpers.

- `now()` is the only way app code gets the current time: real UTC time + an offset persisted in
  `settings.clock_offset_ms` (so fast-forward survives restarts and is shared by every process).
  Never call datetime.now()/utcnow() elsewhere (a test enforces this).
- IST helpers use zoneinfo explicitly, so results never depend on the server's TZ.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def _real_utc() -> datetime:
    return datetime.now(UTC)


def real_now() -> datetime:
    """Un-offset wall-clock time. ONLY for crash-detection leases, which must not jump when the
    simulated clock is fast-forwarded. Everything user-visible/scheduled must use now()."""
    return _real_utc()


def get_offset_ms() -> int:
    from ..db import get_db  # lazy: db.seed imports this module
    cfg = get_db().settings.find_one({"_id": "config"}, {"clock_offset_ms": 1}) or {}
    return int(cfg.get("clock_offset_ms", 0))


def now() -> datetime:
    """Current (possibly fast-forwarded) time as tz-aware UTC."""
    return _real_utc() + timedelta(milliseconds=get_offset_ms())


def advance(hours: float = 0, minutes: float = 0) -> int:
    """Move the clock forward by hours+minutes. Atomic ($inc). Returns the new offset in ms."""
    from ..db import get_db
    delta_ms = round(hours * 3_600_000 + minutes * 60_000)
    if delta_ms <= 0:
        raise ValueError("advance must be positive")
    doc = get_db().settings.find_one_and_update(
        {"_id": "config"}, {"$inc": {"clock_offset_ms": delta_ms}}, upsert=True, return_document=True)
    return int(doc["clock_offset_ms"])


def reset() -> int:
    from ..db import get_db
    get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": 0}}, upsert=True)
    return 0


# ---- IST helpers (pure) ----
def to_ist(dt: datetime) -> datetime:
    """Aware datetime -> same instant on the IST wall clock."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime: pass a tz-aware value")
    return dt.astimezone(IST)


def from_ist(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """An IST wall-clock time -> tz-aware UTC instant."""
    return datetime(year, month, day, hour, minute, tzinfo=IST).astimezone(UTC)


def fmt_ist(dt: datetime) -> str:
    return to_ist(dt).strftime("%Y-%m-%d %H:%M IST")


def ist_date(dt: datetime) -> str:
    return to_ist(dt).strftime("%Y-%m-%d")
