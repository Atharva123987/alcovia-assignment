import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.timeutil import IST, UTC, from_ist
from app.services import quiet_hours as Q

DEFAULT = {"quiet_start": "20:00", "quiet_end": "08:00"}
DAY = {"quiet_start": "13:00", "quiet_end": "15:00"}       # does not cross midnight


def ist(h, m=0, s=0, us=0, day=14):
    return datetime(2026, 12, day, h, m, s, us, tzinfo=IST)


def nxt(dt, cfg=DEFAULT):
    return Q.next_allowed_time(dt, cfg)


@pytest.mark.parametrize("at, expect", [
    (ist(22), ist(8, day=15)),                  # passing criterion: 22:00 -> 08:00 next day
    (ist(2), ist(8)),                           # small hours -> same day 08:00
    (ist(0), ist(8)),
    (ist(23, 59, 59), ist(8, day=15)),
    (ist(23, 59, 59, 999999), ist(8, day=15)),
    (ist(7, 59), ist(8)),
    (ist(7, 59, 59, 999999), ist(8)),
    (ist(20), ist(8, day=15)),                  # exactly quiet_start is quiet
    (ist(20, 0, 0, 1), ist(8, day=15)),
    (ist(8), ist(8)),                           # exactly quiet_end is allowed
    (ist(8, 0, 0, 1), ist(8, 0, 0, 1)),
    (ist(19, 59), ist(19, 59)),
    (ist(19, 59, 59, 999999), ist(19, 59, 59, 999999)),
    (ist(12, 30), ist(12, 30)),
])
def test_default_window_fixed_instants(at, expect):
    assert nxt(at) == expect


def test_month_and_year_rollover():
    assert nxt(datetime(2026, 12, 31, 22, 0, tzinfo=IST)) == datetime(2027, 1, 1, 8, 0, tzinfo=IST)
    assert nxt(datetime(2026, 2, 28, 23, 0, tzinfo=IST)) == datetime(2026, 3, 1, 8, 0, tzinfo=IST)


@pytest.mark.parametrize("at, expect", [
    (ist(13), ist(15)), (ist(14, 30), ist(15)), (ist(14, 59, 59), ist(15)),
    (ist(15), ist(15)), (ist(12, 59), ist(12, 59)), (ist(22), ist(22)), (ist(2), ist(2)),
])
def test_window_that_does_not_cross_midnight(at, expect):
    assert nxt(at, DAY) == expect


def test_custom_window_from_settings_with_minutes():
    cfg = {"quiet_start": "21:30", "quiet_end": "06:45"}
    assert nxt(ist(21, 29), cfg) == ist(21, 29)
    assert nxt(ist(21, 30), cfg) == ist(6, 45, day=15)
    assert nxt(ist(6, 44), cfg) == ist(6, 45)
    assert nxt(ist(6, 45), cfg) == ist(6, 45)


def test_is_quiet_predicate_boundaries():
    assert Q.is_quiet(ist(20), DEFAULT) and Q.is_quiet(ist(0), DEFAULT) and Q.is_quiet(ist(7, 59, 59), DEFAULT)
    assert not Q.is_quiet(ist(8), DEFAULT) and not Q.is_quiet(ist(19, 59, 59), DEFAULT)
    assert Q.is_quiet(ist(13), DAY) and not Q.is_quiet(ist(15), DAY) and not Q.is_quiet(ist(12), DAY)


def test_same_result_for_utc_and_ist_representations_and_result_is_utc():
    at_ist = ist(22)
    at_utc = at_ist.astimezone(UTC)
    at_ny = at_ist.astimezone(timezone(timedelta(hours=-5)))
    r = nxt(at_ist)
    assert nxt(at_utc) == r == nxt(at_ny) and r.utcoffset() == timedelta(0) and r.tzinfo is not None
    assert r == from_ist(2026, 12, 15, 8, 0)
    assert nxt(ist(10)).utcoffset() == timedelta(0)        # unchanged instants come back UTC-aware too


def test_utc_instant_in_the_ist_morning_is_judged_by_ist_not_utc():
    at = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)         # 21:30 IST: quiet in IST though "daytime" in UTC
    assert nxt(at) == from_ist(2026, 12, 15, 8, 0)
    at = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)          # 08:30 IST: allowed
    assert nxt(at) == at


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        nxt(datetime(2026, 12, 14, 22, 0))
    with pytest.raises(ValueError):
        Q.is_quiet(datetime(2026, 12, 14, 22, 0), DEFAULT)


@pytest.mark.parametrize("cfg", [DEFAULT, DAY, {"quiet_start": "21:30", "quiet_end": "06:45"}, {"quiet_start": "00:00", "quiet_end": "23:59"},
                                 {"quiet_start": "23:59", "quiet_end": "00:00"}, {"quiet_start": "08:00", "quiet_end": "20:00"}])
def test_sweep_every_minute_for_several_days(cfg):
    start = datetime(2026, 12, 14, 0, 0, tzinfo=IST)
    for i in range(0, 4 * 24 * 60, 1):
        at = start + timedelta(minutes=i)
        for extra in (timedelta(0), timedelta(seconds=59, microseconds=999999)):
            t = at + extra
            r = nxt(t, cfg)
            assert r >= t, (t, r)                                    # never earlier
            assert not Q.is_quiet(r, cfg), (t, r)                    # never lands inside quiet hours
            assert nxt(r, cfg) == r, (t, r)                          # idempotent
            if not Q.is_quiet(t, cfg):
                assert r == t                                        # allowed instants are untouched
            else:
                assert r - t <= timedelta(hours=24) and r.astimezone(IST).strftime("%H:%M") == cfg["quiet_end"]


def test_reads_settings_from_db_when_not_given(database):
    database.settings.update_one({"_id": "config"}, {"$set": {"quiet_start": "13:00", "quiet_end": "15:00"}}, upsert=True)
    assert Q.next_allowed_time(ist(14)) == ist(15) and Q.next_allowed_time(ist(22)) == ist(22)
    database.settings.update_one({"_id": "config"}, {"$set": {"quiet_start": "20:00", "quiet_end": "08:00"}})
    assert Q.next_allowed_time(ist(22)) == ist(8, day=15)           # picked up immediately, no cache


def test_module_is_pure_no_wall_clock():
    src = Path(Q.__file__).read_text()
    assert "now(" not in src


PROBE = """
import json
from datetime import datetime, timezone
from app.services.quiet_hours import next_allowed_time, is_quiet
cfg = {"quiet_start": "20:00", "quiet_end": "08:00"}
out = []
for h, m in [(22, 0), (2, 0), (7, 59), (8, 0), (19, 59), (20, 0)]:
    at = datetime(2026, 12, 14, h, m, tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Kolkata"))
    out.append([next_allowed_time(at, cfg).isoformat(), is_quiet(at, cfg)])
print(json.dumps(out))
"""


def test_results_identical_under_different_process_timezones():
    res = {}
    for tz in ["UTC", "America/New_York", "Pacific/Auckland", "Asia/Kolkata"]:
        out = subprocess.run([sys.executable, "-c", PROBE], cwd=Path(__file__).resolve().parents[1], env={**os.environ, "TZ": tz},
                             capture_output=True, text=True, check=True)
        res[tz] = json.loads(out.stdout)
    assert len({json.dumps(v) for v in res.values()}) == 1
    first = res["UTC"]
    assert first[0] == ["2026-12-15T02:30:00+00:00", True]        # 22:00 IST -> 08:00 IST next day = 02:30 UTC
    assert first[1] == ["2026-12-14T02:30:00+00:00", True] and first[3][1] is False and first[4][1] is False
