"""All stored timestamps are timezone-aware UTC; IST conversion happens only at scheduling/display time."""
from datetime import datetime, timezone


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
