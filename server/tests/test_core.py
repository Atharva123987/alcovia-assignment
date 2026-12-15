import os
import time
from datetime import timedelta

from app.core import timeutil


def test_runs_under_non_ist_timezone():
    assert os.environ["TZ"] == "America/Los_Angeles"
    if hasattr(time, "tzset"):
        assert time.timezone != -19800


def test_timestamps_are_utc_aware(database):
    n = timeutil.now()
    assert n.tzinfo is not None and n.utcoffset() == timedelta(0)


def test_default_uri_when_env_missing(monkeypatch):
    monkeypatch.delenv("MONGODB_URI", raising=False)
    from app.core.config import mongodb_uri

    assert mongodb_uri() == "mongodb://localhost:27017/alcovia"
