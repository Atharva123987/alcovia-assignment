from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.collection import Collection

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import engagement as E
from app.services import settings as S
from app.services import study_nudge as SN
from app.services import templates as T
from app.workers import worker

AH = {"X-App-Secret": "dev_app_secret"}
HA = {"X-Admin-Password": "pw"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"})
        yield c


def ist(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def set_now(dt):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": int((dt - timeutil.real_now()).total_seconds() * 1000)}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def student(n=1, onboarded=ist(10, day=13), phone="+919822223456", **over):
    doc = {"student_name": f"Kid{n}", "parent_name": f"Parent{n}", "parent_phone": "+919811112345", "parent_email": "p@example.com", "student_phone": phone,
           "cro_id": "cro_1", "created_at": ist(9, day=9), "link_sent_at": ist(9, day=9), "form_completed_at": ist(9, 30, day=9), "app_link_sent_at": ist(9, 31, day=9),
           "first_app_login_at": ist(9, 45, day=9), "source": "trial"}
    if onboarded:
        doc["onboarding_completed_at"] = onboarded
    return db.get_db().students.insert_one(doc | over).inserted_id


def msgs(sid, prefix="study-nudge"):
    return list(db.get_db().notifications.find({"student_id": sid, "idempotency_key": {"$regex": f"^{prefix}"}}).sort("created_at", 1))


def keys(sid):
    return [m["idempotency_key"].split(":", 1)[1].split(":", 1)[1] if False else m["idempotency_key"] for m in msgs(sid)]


def log(sid, at):
    set_now(at)
    return E.record_study_log(sid)


# ---------- the ladder, end to end through the worker ----------
def test_student_then_parent_nudge_after_delay_via_worker(client):
    sid = student()
    set_now(ist(10, day=14)); assert SN.ensure_daily_job()
    set_now(ist(17, 55, day=14)); drain()
    assert msgs(sid) == []
    set_now(ist(18, 5, day=14)); drain(); drain()
    m = msgs(sid)
    assert [x["recipient_role"] for x in m] == ["student"] and m[0]["idempotency_key"] == f"study-nudge:{sid}:2026-12-14:student"
    assert "Kid1" in m[0]["body"] and m[0]["status"] == "delivered"
    follow = db.get_db().jobs.find_one({"type": "study_nudge_parent"})
    assert follow["run_at"].astimezone(IST).hour == 19 and follow["status"] == "pending"
    set_now(ist(19, 10, day=14)); drain(); drain()
    assert [x["recipient_role"] for x in msgs(sid)] == ["student", "parent"] and msgs(sid)[1]["idempotency_key"].endswith(":2026-12-14:parent")
    nxt = db.get_db().jobs.find_one({"type": "study_nudge_daily", "status": "pending"})
    assert nxt["dedupe_key"] == "study_nudge_daily:2026-12-15" and nxt["run_at"].astimezone(IST).strftime("%H:%M") == "18:00"
    assert db.get_db().jobs.count_documents({"type": "study_nudge_daily", "status": "pending"}) == 1


def test_log_stops_the_pending_parent_followup_and_further_nudges(client):
    sid = student()
    set_now(ist(18, 1)); SN.run_daily(); drain()
    assert len(msgs(sid)) == 1
    r = client.post("/api/app/study-log", headers=AH, json={"student_id": str(sid), "note": "did maths"})
    assert r.status_code == 200 and r.json() == {"logged": True, "already_logged": False, "date": "2026-12-14"}
    set_now(ist(19, 5)); drain(); drain()
    assert len(msgs(sid)) == 1                                              # follow-up ran, found the log, sent nothing
    assert SN.run_parent_followup(sid, "2026-12-14") == "logged"
    set_now(ist(20, 30)); assert SN.run_daily()["logged"] == 1 and len(msgs(sid)) == 1


def test_daily_run_twice_sends_once(client):
    sid = student()
    set_now(ist(18, 1))
    SN.run_daily(); SN.run_daily(); drain()
    assert len(msgs(sid)) == 1 and db.get_db().jobs.count_documents({"type": "study_nudge_parent"}) == 1


def test_student_without_phone_goes_straight_to_parent(client):
    sid = student(phone="")
    set_now(ist(18, 1)); c = SN.run_daily(); drain()
    m = msgs(sid)
    assert c["parent_nudged"] == 1 and [x["recipient_role"] for x in m] == ["parent"] and m[0]["reason"] == "student_no_phone"
    assert db.get_db().jobs.count_documents({"type": "study_nudge_parent"}) == 0


def test_paused_not_onboarded_and_logged_today_get_nothing(client):
    paused, new, done = student(1, paused=True), student(2, onboarded=None), student(3)
    log(done, ist(12))
    set_now(ist(18, 1)); c = SN.run_daily(); drain()
    assert c["checked"] == 1 and c["logged"] == 1 and all(msgs(s) == [] for s in (paused, new, done))
    db.get_db().students.update_one({"_id": done}, {"$set": {"paused": True}})
    assert SN.run_parent_followup(done, "2026-12-14") == "paused"


def test_paused_after_student_nudge_blocks_parent_followup(client):
    sid = student()
    set_now(ist(18, 1)); SN.run_daily()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": True}})
    set_now(ist(19, 5)); drain(); drain()
    assert len(msgs(sid)) == 1


def test_inactivity_days_threshold(client):
    sid = student(onboarded=ist(10, day=14))
    S.update_settings({"inactivity_days": 2})
    set_now(ist(18, 1, day=14)); assert SN.run_daily()["below_threshold"] == 1 and msgs(sid) == []     # day of onboarding: 1 missed day (today)
    set_now(ist(18, 1, day=15)); assert SN.run_daily()["below_threshold"] == 1 and msgs(sid) == []
    set_now(ist(18, 1, day=16)); SN.run_daily()                                                       # missed 15 + today = 2
    assert len(msgs(sid)) == 1 and msgs(sid)[0]["idempotency_key"].endswith("2026-12-16:student")


# ---------- CRO escalation per streak ----------
def test_one_escalation_per_streak_with_context_and_new_streak_after_a_log(client):
    sid = student(onboarded=ist(10, day=10))
    for day in (11, 12, 13):                                               # missed 11,12 (+today 13): streak < 3 up to yesterday
        set_now(ist(18, 1, day=day)); SN.run_daily()
        assert msgs(sid, "study-escalation") == []
    set_now(ist(18, 1, day=14)); SN.run_daily()                            # missed 11,12,13 -> escalate
    esc = msgs(sid, "study-escalation")
    assert [e["idempotency_key"] for e in esc] == [f"study-escalation:{sid}:2026-12-11"] and esc[0]["recipient_role"] == "cro"
    b = esc[0]["body"]
    assert "Kid1" in b and "3 day(s) in a row" in b and "since 2026-12-11" in b and "last log: never" in b
    assert "+919811112345" in b and "p@example.com" in b and "Stage: Onboarded" in b
    for day in (15, 16):                                                   # same streak, no re-escalation
        set_now(ist(18, 1, day=day)); SN.run_daily()
    assert len(msgs(sid, "study-escalation")) == 1
    log(sid, ist(12, day=17))                                              # log ends the streak
    for day in (18, 19, 20):
        set_now(ist(18, 1, day=day)); SN.run_daily()
        assert len(msgs(sid, "study-escalation")) == 1
    set_now(ist(18, 1, day=21)); SN.run_daily()                            # missed 18,19,20 -> second escalation
    esc = msgs(sid, "study-escalation")
    assert len(esc) == 2 and esc[1]["idempotency_key"] == f"study-escalation:{sid}:2026-12-18" and "last log: 2026-12-17" in esc[1]["body"]
    assert len(msgs(sid, "study-nudge")) >= 8                              # daily nudges continued meanwhile


def test_escalation_threshold_is_configurable(client):
    sid = student(onboarded=ist(10, day=12))
    S.update_settings({"study_cro_after_days": 1})
    set_now(ist(18, 1, day=13)); SN.run_daily()
    assert msgs(sid, "study-escalation") == []
    set_now(ist(18, 1, day=14)); SN.run_daily()
    assert len(msgs(sid, "study-escalation")) == 1


def test_escalation_reaches_worker_and_needs_no_phone(client):
    sid = student(onboarded=ist(10, day=10), phone="")
    set_now(ist(18, 1, day=14)); SN.run_daily(); drain()
    assert msgs(sid, "study-escalation")[0]["status"] == "delivered"


# ---------- quiet hours and clock ----------
def test_nudge_time_in_quiet_hours_runs_at_quiet_end_and_evaluates_that_day(client):
    sid = student(onboarded=ist(10, day=13))
    S.update_settings({"study_nudge_time": "22:00"})
    set_now(ist(10, day=14)); SN.ensure_daily_job()
    j = db.get_db().jobs.find_one({"type": "study_nudge_daily"})
    assert j["dedupe_key"] == "study_nudge_daily:2026-12-14" and j["run_at"].astimezone(IST) == ist(8, day=15)
    set_now(ist(22, 30, day=14)); drain(); assert msgs(sid) == []
    set_now(ist(8, 1, day=15)); drain(); drain()
    assert msgs(sid)[0]["idempotency_key"] == f"study-nudge:{sid}:2026-12-15:student"          # the date of the ACTUAL run
    assert db.get_db().jobs.find_one({"type": "study_nudge_daily", "status": "pending"})["dedupe_key"] == "study_nudge_daily:2026-12-15"


def test_parent_followup_pushed_past_midnight_is_stale(client):
    sid = student()
    S.update_settings({"study_parent_delay_hours": 3})
    set_now(ist(18, 1)); SN.run_daily()
    f = db.get_db().jobs.find_one({"type": "study_nudge_parent"})
    assert f["run_at"].astimezone(IST) == ist(8, day=15)                                        # 21:01 is quiet
    set_now(ist(8, 1, day=15)); assert SN.run_parent_followup(sid, "2026-12-14") == "stale" and len(msgs(sid)) == 1


def test_next_occurrence_and_bootstrap(client):
    assert SN.next_occurrence(ist(17, 59))[0] == "2026-12-14" and SN.next_occurrence(ist(18, 0))[0] == "2026-12-15" and SN.next_occurrence(ist(18, 1))[1] == ist(18, day=15).astimezone(timeutil.UTC)


def test_bootstrap_idempotent_and_survives_restarts(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "1"); monkeypatch.setenv("WORKER_INTERVAL_SECONDS", "3600")
    for _ in range(3):
        with TestClient(app):
            pass
    db.init_db(test_uri)
    assert db.get_db().jobs.count_documents({"type": "study_nudge_daily"}) == 1
    first = db.get_db().jobs.find_one({"type": "study_nudge_daily"})
    set_now(first["run_at"] + timedelta(minutes=5)); drain()                                  # runs, enqueues tomorrow's
    assert db.get_db().jobs.count_documents({"type": "study_nudge_daily", "status": "pending"}) == 1 and db.get_db().jobs.count_documents({"type": "study_nudge_daily"}) == 2
    assert SN.ensure_daily_job() is False
    db.get_db().jobs.update_many({"type": "study_nudge_daily", "status": "pending"}, {"$set": {"status": "done"}})          # chain broken
    assert SN.ensure_daily_job() is True and db.get_db().jobs.count_documents({"type": "study_nudge_daily", "status": "pending"}) == 1
    db.close()


def test_server_timezone_independent(client, monkeypatch):
    import os, time as _t
    if hasattr(_t, "tzset"):
        monkeypatch.setenv("TZ", "America/Los_Angeles"); _t.tzset()
    sid = student()
    set_now(ist(0, 30, day=15)); SN.run_daily()                    # 00:30 IST = previous day in UTC/LA: the IST date must still be 15
    assert msgs(sid)[0]["idempotency_key"].endswith("2026-12-15:student")


# ---------- batches ----------
def test_batches_of_250_students_use_constant_queries_per_page(client, monkeypatch):
    db.get_db().students.insert_many([{"student_name": f"K{i}", "parent_name": "P", "parent_phone": "+919811112345", "student_phone": "", "cro_id": "cro_1", "created_at": ist(9, day=9),
                                       "first_app_login_at": ist(9, day=9), "onboarding_completed_at": ist(10, day=13)} for i in range(250)])
    calls = []
    for name in ("find", "aggregate"):
        real = getattr(Collection, name)
        monkeypatch.setattr(Collection, name, (lambda real, name: lambda self, *a, **k: (calls.append((self.name, name)), real(self, *a, **k))[1])(real, name))
    set_now(ist(18, 1))
    c = SN.run_daily()
    assert c["checked"] == 250 and c["parent_nudged"] == 250
    assert calls.count(("engagement_events", "aggregate")) == 3 and ("engagement_events", "find") not in calls        # one aggregate per page of 100, never per student
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^study-nudge"}}) == 250


# ---------- endpoint ----------
def test_study_log_endpoint_cases(client):
    sid, fresh = student(), student(2, first_app_login_at=None)
    url = "/api/app/study-log"
    assert client.post(url, json={"student_id": str(sid)}).status_code == 401 and client.post(url, headers=HA, json={"student_id": str(sid)}).status_code == 401
    assert client.post(url, headers=AH, json={"student_id": str(ObjectId())}).status_code == 404
    for bad in ({"student_id": "nope"}, {}, {"student_id": str(sid), "note": "x" * 501}, {"student_id": str(sid), "date": "2020-01-01"}, {"student_id": str(sid), "note": 5}):
        assert client.post(url, headers=AH, json=bad).status_code == 422, bad
    assert client.post(url, headers=AH, json={"student_id": str(fresh)}).status_code == 403
    assert db.get_db().engagement_events.count_documents({}) == 0
    set_now(ist(12))
    r1 = client.post(url, headers=AH, json={"student_id": str(sid), "note": "  read ch 3  "})
    r2 = client.post(url, headers=AH, json={"student_id": str(sid), "note": "again"})
    assert r1.json()["logged"] and r2.json() == {"logged": False, "already_logged": True, "date": "2026-12-14"}
    rows = list(db.get_db().engagement_events.find({"student_id": sid}))
    assert len(rows) == 1 and rows[0]["note"] == "read ch 3" and rows[0]["date"] == "2026-12-14" and rows[0]["type"] == "study_log"
    assert client.post(url, headers=AH, json={"student_id": str(sid), "note": "x" * 500}).status_code == 200
    set_now(ist(12, day=15)); assert client.post(url, headers=AH, json={"student_id": str(sid)}).json()["logged"]                # next IST day logs again
    set_now(ist(0, 5, day=16)); assert client.post(url, headers=AH, json={"student_id": str(sid)}).json()["date"] == "2026-12-16"
    assert E.record_study_log(sid)["already_logged"]
    r = client.post(url, headers=AH, json={"student_id": str(fresh), "note": ""})
    assert r.status_code == 403


def test_settings_validation_for_new_keys(client):
    assert S.DEFAULTS["study_nudge_time"] == "18:00" and S.DEFAULTS["study_parent_delay_hours"] == 1 and S.DEFAULTS["study_cro_after_days"] == 3
    for bad in ({"study_nudge_time": "25:00"}, {"study_nudge_time": "6pm"}, {"study_parent_delay_hours": 0}, {"study_parent_delay_hours": 25}, {"study_parent_delay_hours": "x"},
                {"study_cro_after_days": 0}, {"study_cro_after_days": 2.5}, {"study_cro_after_days": 366}):
        with pytest.raises(S.SettingsError):
            S.update_settings(bad)
    assert S.update_settings({"study_nudge_time": "21:15", "study_parent_delay_hours": 1.5, "study_cro_after_days": 5})["study_nudge_time"] == "21:15"
    h = client.get("/admin/config").text
    for k in ("study_nudge_time", "study_parent_delay_hours", "study_cro_after_days"):
        assert f'name="{k}"' in h
    r = client.post("/admin/config", data={"study_nudge_time": "99:99"})
    assert r.status_code == 400 and "study_nudge_time" in r.text


def test_template_placeholders_registered(client):
    assert T.validate_body("study_escalation_cro", T.DEFAULT_TEMPLATES["study_escalation_cro"]) == []
    assert "{{days_inactive}}" in client.get("/admin/templates/study_escalation_cro").text


# ---------- student page + demo tools ----------
def test_student_page_engagement_block(client):
    sid, new = student(onboarded=ist(10, day=10)), student(2, onboarded=None)
    set_now(ist(15, day=14))
    h = client.get(f"/admin/students/{sid}").text
    assert "last study log: never" in h and "inactivity streak: 3 day(s) since 2026-12-11" in h
    log(sid, ist(16, day=14))
    h = client.get(f"/admin/students/{sid}").text
    assert "last study log: 2026-12-14 (today)" in h and "inactivity streak: 0 day(s)" in h
    assert "not onboarded yet" in client.get(f"/admin/students/{new}").text
    SN.run_daily(); set_now(ist(18, 1, day=15)); SN.run_daily()
    assert "study_nudge" in client.get(f"/admin/students/{sid}").text or "nudge_student" in client.get(f"/admin/students/{sid}").text


def test_demo_tools_study_log_and_run_nudges(client):
    sid, fresh = student(), student(2, first_app_login_at=None)
    set_now(ist(18, 1))
    r = client.post("/admin/demo/study-nudges")
    assert r.status_code == 200 and "student_nudged" in r.text and len(msgs(sid)) == 1
    assert client.post("/admin/demo/study-nudges").status_code == 200 and len(msgs(sid)) == 1                  # repeat: nothing new
    r = client.post("/admin/demo/study-log", data={"student_id": str(sid)})
    assert "Study log recorded for 2026-12-14" in r.text and "Already logged today" in client.post("/admin/demo/study-log", data={"student_id": str(sid)}).text
    assert client.post("/admin/demo/study-log", data={"student_id": "zz"}).status_code == 400
    assert client.post("/admin/demo/study-log", data={"student_id": str(ObjectId())}).status_code == 404
    assert client.post("/admin/demo/study-log", data={"student_id": str(fresh)}).status_code == 403
    c = TestClient(app)
    assert c.post("/admin/demo/study-nudges", follow_redirects=False).status_code == 401 and c.post("/admin/demo/study-log", data={"student_id": str(sid)}).status_code == 401
