import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as appdb
from app.core import timeutil
from app.main import app

H = {"X-Admin-Password": "pw"}
APP_DIR = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with TestClient(app) as c:
        yield c


def drift(n):  # how far now() is ahead of the real clock
    return n - datetime.now(UTC)


def test_now_is_real_time_by_default(database):
    assert abs(drift(timeutil.now())) < timedelta(seconds=2)
    assert timeutil.get_offset_ms() == 0


def test_advance_4h_is_exact_and_now_shifts_by_4h(client):
    r = client.post("/admin/clock/advance", json={"hours": 4}, headers=H)
    assert r.status_code == 200 and r.json()["offset_ms"] == 4 * 3600 * 1000
    assert timedelta(hours=4) - timedelta(seconds=2) < drift(timeutil.now()) < timedelta(hours=4, seconds=2)


def test_advance_persists_across_restart(test_uri):
    appdb.init_db(test_uri)
    timeutil.advance(hours=4)
    appdb.close()
    appdb.init_db(test_uri)  # "restart": re-init (re-seed must not reset the offset)
    assert timeutil.get_offset_ms() == 4 * 3600 * 1000
    assert timedelta(hours=4) - timedelta(seconds=2) < drift(timeutil.now()) < timedelta(hours=4, seconds=2)
    appdb.close()


def test_advances_accumulate_and_minutes_work(client):
    client.post("/admin/clock/advance", json={"hours": 1}, headers=H)
    client.post("/admin/clock/advance", json={"minutes": 30}, headers=H)
    r = client.post("/admin/clock/advance", json={"hours": 0.5, "minutes": 15}, headers=H)
    assert r.json()["offset_ms"] == (60 + 30 + 30 + 15) * 60_000


def test_reset_returns_offset_to_zero(client):
    client.post("/admin/clock/advance", json={"hours": 5}, headers=H)
    r = client.post("/admin/clock/reset", headers=H)
    assert r.json()["offset_ms"] == 0 and client.get("/admin/clock", headers=H).json()["offset_ms"] == 0
    assert abs(drift(timeutil.now())) < timedelta(seconds=2)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"hours": 0},
        {"minutes": 0},
        {"hours": 0, "minutes": 0},
        {"hours": -1},
        {"minutes": -5},
        {"hours": 5, "minutes": -1},
        {"hours": "abc"},
        {"hours": None},
        {"hours": 1e9},
        {"hours": 0.0000001},
    ],
)
def test_invalid_advance_rejected_and_offset_unchanged(client, body):
    assert client.post("/admin/clock/advance", json=body, headers=H).status_code == 422
    assert client.get("/admin/clock", headers=H).json()["offset_ms"] == 0


def test_nan_and_infinity_rejected(client):
    for raw in ('{"hours": NaN}', '{"hours": Infinity}'):
        r = client.post("/admin/clock/advance", content=raw, headers={**H, "content-type": "application/json"})
        assert r.status_code == 422
    assert client.get("/admin/clock", headers=H).json()["offset_ms"] == 0


def test_clock_endpoints_require_admin(client):
    for method, path in [("GET", "/admin/clock"), ("POST", "/admin/clock/advance"), ("POST", "/admin/clock/reset")]:
        assert client.request(method, path, json={"hours": 1}).status_code == 401
        assert client.request(method, path, json={"hours": 1}, headers={"X-Admin-Password": "x"}).status_code == 401
    assert client.get("/admin/clock", headers=H).json()["offset_ms"] == 0


# ---- IST helpers ----
INSTANT = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)  # = 10:00 IST


def test_ist_formatting_fixed_values():
    assert timeutil.fmt_ist(INSTANT) == "2026-12-14 10:00 IST"
    assert timeutil.fmt_ist(datetime(2026, 12, 14, 19, 0, tzinfo=UTC)) == "2026-12-15 00:30 IST"  # date rolls over
    assert timeutil.ist_date(datetime(2026, 12, 14, 18, 29, tzinfo=UTC)) == "2026-12-14"
    assert timeutil.from_ist(2026, 12, 14, 10, 0) == INSTANT
    assert timeutil.to_ist(INSTANT).utcoffset() == timedelta(hours=5, minutes=30)


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        timeutil.to_ist(datetime(2026, 12, 14, 4, 30))


PROBE = (
    "import json,time;from datetime import datetime,timezone;from app.core import timeutil as t;"
    "i=datetime(2026,12,14,4,30,tzinfo=timezone.utc);"
    "print(json.dumps([t.fmt_ist(i),t.ist_date(i),t.from_ist(2026,12,14,10,0).isoformat(),"
    "t.fmt_ist(datetime(2026,12,14,19,0,tzinfo=timezone.utc)),str(datetime.now().astimezone().utcoffset())]))"
)


def test_ist_results_identical_under_different_process_timezones():
    """Real different process TZs via subprocess (time.tzset doesn't exist on Windows)."""
    results = {}
    for tz in ["UTC", "America/New_York", "Pacific/Auckland"]:
        env = {**os.environ, "TZ": tz}
        out = subprocess.run([sys.executable, "-c", PROBE], cwd=APP_DIR.parent, env=env, capture_output=True, text=True, check=True)
        results[tz] = json.loads(out.stdout)
    ist_parts = {tz: r[:4] for tz, r in results.items()}
    assert ist_parts["UTC"] == ist_parts["America/New_York"] == ist_parts["Pacific/Auckland"]
    assert ist_parts["UTC"][0] == "2026-12-14 10:00 IST"
    if hasattr(time, "tzset"):  # POSIX: TZ env really changes local time, so the probe is meaningful
        assert len({r[4] for r in results.values()}) == 3
    # (Windows ignores the TZ env var for local time; the IST helpers never use local time anyway.)


def test_no_direct_wall_clock_calls_outside_timeutil():
    bad = re.compile(r"datetime\.(now|utcnow|today)\(|time\.time\(\)|date\.today\(")
    offenders = [str(p.relative_to(APP_DIR)) for p in APP_DIR.rglob("*.py") if p.name != "timeutil.py" and bad.search(p.read_text(encoding="utf-8"))]
    assert offenders == []
