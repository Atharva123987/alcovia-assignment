import os
import time
import uuid

# Force a non-IST server timezone for the whole suite: nothing may depend on local TZ.
os.environ["TZ"] = "America/Los_Angeles"
if hasattr(time, "tzset"):
    time.tzset()

import pytest

os.environ.setdefault("WORKER_ENABLED", "0")  # tests tick the worker manually
from pymongo import MongoClient

from app import db as appdb

BASE = os.environ.get("TEST_MONGO_BASE", "mongodb://localhost:27017")


@pytest.fixture()
def test_uri():
    """A throwaway database per test, dropped afterwards."""
    name = f"alcovia_test_{uuid.uuid4().hex[:10]}"
    yield f"{BASE}/{name}"
    c = MongoClient(BASE)
    c.drop_database(name)
    c.close()


@pytest.fixture()
def database(test_uri):
    d = appdb.init_db(test_uri)
    yield d
    appdb.close()
