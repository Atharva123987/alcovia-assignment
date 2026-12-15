"""Smoke test for `python -m app.demo`: seeds a THROWAWAY database (never `alcovia`), through the real flows."""
import uuid

import pytest
from pymongo import MongoClient

from app import db, demo
from app.core import timeutil
from app.core.config import mongodb_uri
from app.services import stage as stage_svc
from app.services.notify import attention_items

BASE = "mongodb://localhost:27017"


@pytest.fixture()
def name():
    n = f"alcovia_test_demo_{uuid.uuid4().hex[:8]}"
    yield n
    c = MongoClient(BASE)
    c.drop_database(n)
    c.close()


def dev_counts():
    c = MongoClient(BASE)
    d = c["alcovia"]
    out = {k: d[k].count_documents({}) for k in ("students", "notifications", "jobs")} | {"offset": (d.settings.find_one({"_id": "config"}) or {}).get("clock_offset_ms")}
    c.close()
    return out


def test_demo_seeds_every_stage_and_never_touches_dev(name, capsys):
    before = dev_counts()
    s = demo.main(db_name=name)
    assert len(s["students"]) == 9 and s["notifications"] > 60 and s["offset_ms"] > 3 * 86_400_000
    assert dev_counts() == before                                              # the dev database is untouched
    db.init_db(f"{BASE}/{name}")
    try:
        d = db.get_db()
        stages = {st["student_name"]: stage_svc.get_stage(st).stage for st in d.students.find({})}
        assert set(stages.values()) == {"Link sent", "App link sent", "Installed and logged in", "Onboarded"}
        assert stages["Om (onboarded)"] == "Onboarded" and stages["Ira (mid-onboarding)"] == "Installed and logged in" and stages["Farhan (app link sent)"] == "App link sent"
        assert d.students.find_one({"student_name": "Pia (paused)"})["paused"] is True and d.students.count_documents({"source": "trial"}) == 1
        problems = {(i["problem"]) for i in attention_items()}
        assert {"delivery_failed", "parent_unresponsive"} <= problems
        esha = d.students.find_one({"student_name": "Esha (unresponsive)"})
        assert esha["form_reminders_sent"] == 6 and "form" in esha["escalations"]
        assert d.engagement_events.count_documents({"type": "study_log"}) == 2
        assert d.notifications.count_documents({"idempotency_key": {"$regex": "^form-reminder:"}}) > 0
        assert all("stage" not in st for st in d.students.find({}))
    finally:
        db.close()
    demo.report(s)
    out = capsys.readouterr().out
    assert "uvicorn app.main:app" in out and name in out


def test_rerun_resets_and_does_not_duplicate(name):
    a = demo.main(db_name=name)
    b = demo.main(db_name=name)
    assert len(b["students"]) == 9 and b["notifications"] == a["notifications"]
    c = MongoClient(BASE)
    assert c[name].students.count_documents({}) == 9
    c.close()


@pytest.mark.parametrize("bad", ["alcovia", "production", "prod_db", "x", "alcovia dev", "a;b", "../alcovia", ""])
def test_refuses_dangerous_names(bad):
    before = dev_counts()
    with pytest.raises(demo.DemoRefused):
        demo.check_name(bad)
    assert dev_counts() == before


def test_refuses_the_configured_dev_db_even_if_it_contains_demo(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "mongodb://localhost:27017/my_demo_db")
    with pytest.raises(demo.DemoRefused):
        demo.check_name("my_demo_db")
    demo.check_name("another_demo_db")


def test_report_never_prints_the_password(name, capsys, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "super-secret-pw-123")
    demo.report({"db": name, "students": [], "notifications": 0, "failed": 0, "offset_ms": 0, "now_ist": "x"})
    assert "super-secret-pw-123" not in capsys.readouterr().out
