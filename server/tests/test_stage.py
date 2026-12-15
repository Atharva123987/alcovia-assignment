import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import stage as S
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.workers import worker

UTC = timezone.utc
T0 = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)
NAMES = ["Triggered", "Link sent", "Form completed", "App link sent", "Installed and logged in", "Onboarded"]
FIELDS = ["created_at", "link_sent_at", "form_completed_at", "app_link_sent_at", "first_app_login_at", "onboarding_completed_at"]


def doc(upto: int, **extra):
    """A student with the facts of stages 0..upto set, each an hour apart."""
    d = {"_id": ObjectId()}
    for i in range(upto + 1):
        d[FIELDS[i]] = T0 + timedelta(hours=i)
    return d | extra


# ---------- pure ----------
@pytest.mark.parametrize("i", range(6))
def test_each_stage_and_its_since_from_facts(i):
    info = S.get_stage(doc(i))
    assert (info.stage, info.index, info.since) == (NAMES[i], i, T0 + timedelta(hours=i))
    assert info.inconsistent == [] and info.paused is False


def test_stage_names_are_exactly_the_specified_ones():
    assert [n for n, _ in S.STAGES] == NAMES and [f for _, f in S.STAGES] == FIELDS


def test_triggered_with_only_created_at_and_fallback_to_object_id_time():
    d = {"_id": ObjectId(), "created_at": T0}
    assert S.get_stage(d).stage == "Triggered" and S.get_stage(d).since == T0
    d2 = {"_id": ObjectId()}                                          # no created_at at all: still Triggered, no crash
    assert S.get_stage(d2).stage == "Triggered" and S.get_stage(d2).since == d2["_id"].generation_time


def test_out_of_order_facts_use_the_furthest_stage_and_flag_what_is_missing():
    d = {"_id": ObjectId(), "created_at": T0, "first_app_login_at": T0 + timedelta(hours=9)}      # logged in with no link/form/apk facts
    info = S.get_stage(d)
    assert info.stage == "Installed and logged in" and info.since == T0 + timedelta(hours=9)
    assert info.inconsistent == ["link_sent_at", "form_completed_at", "app_link_sent_at"]
    onboarded = {"_id": ObjectId(), "created_at": T0, "onboarding_completed_at": T0 + timedelta(hours=1), "form_completed_at": T0}
    info = S.get_stage(onboarded)
    assert info.stage == "Onboarded" and info.inconsistent == ["link_sent_at", "app_link_sent_at", "first_app_login_at"]
    gap = doc(2) | {"first_app_login_at": T0 + timedelta(hours=7)}
    assert S.get_stage(gap).inconsistent == ["app_link_sent_at"] and S.get_stage(gap).index == 4


def test_a_later_stage_timestamp_earlier_than_a_previous_one_is_still_fine():
    d = doc(3) | {"link_sent_at": T0 + timedelta(hours=50)}            # clock skew / manual edits: no crash, no reordering
    assert S.get_stage(d).stage == "App link sent"


def test_paused_is_shown_alongside_never_replacing_the_stage():
    for i in range(6):
        info = S.get_stage(doc(i, paused=True))
        assert info.paused is True and info.stage == NAMES[i]
    assert S.get_stage(doc(2, paused=False)).paused is False and S.get_stage(doc(2)).paused is False
    assert S.get_stage(doc(2, paused=None)).paused is False


def test_non_datetime_facts_are_ignored_not_trusted_or_crashing():
    d = doc(1) | {"form_completed_at": "yesterday", "app_link_sent_at": True, "first_app_login_at": 12345, "onboarding_completed_at": {}}
    assert S.get_stage(d).stage == "Link sent" and S.get_stage(d).inconsistent == []


def test_naive_and_aware_datetimes_both_give_aware_utc():
    naive = {"_id": ObjectId(), "created_at": datetime(2026, 12, 14, 4, 30), "link_sent_at": datetime(2026, 12, 14, 5, 0)}       # as Mongo returns them by default
    info = S.get_stage(naive)
    assert info.since == datetime(2026, 12, 14, 5, 0, tzinfo=UTC) and info.since.tzinfo is not None and info.since.utcoffset() == timedelta(0)
    ist = {"_id": ObjectId(), "created_at": datetime(2026, 12, 14, 10, 0, tzinfo=IST)}
    assert S.get_stage(ist).since == datetime(2026, 12, 14, 4, 30, tzinfo=UTC) and S.get_stage(ist).since.utcoffset() == timedelta(0)


def test_stuck_for_uses_the_given_clock_and_never_goes_negative():
    info = S.get_stage(doc(1))
    assert info.stuck_for(T0 + timedelta(hours=3)) == 2 * 3600
    assert info.stuck_for(T0 + timedelta(hours=1)) == 0 and info.stuck_for(T0) == 0                  # before the fact: 0, not negative
    assert info.stuck_for(datetime(2026, 12, 14, 8, 30)) == 3 * 3600                                 # naive "now" is read as UTC


def test_stuck_for_follows_the_fast_forward_clock(database):
    timeutil.reset()
    since = timeutil.now()
    info = S.StageInfo("Link sent", 1, since)
    assert info.stuck_for() < 5
    timeutil.advance(hours=5)
    assert 5 * 3600 <= info.stuck_for() < 5 * 3600 + 10


def test_bulk_helper_is_pure_and_keeps_order():
    docs = [doc(0), doc(3), doc(5, paused=True), doc(1)]
    out = S.stages_for(iter(docs))
    assert [o.stage for o in out] == [NAMES[0], NAMES[3], NAMES[5], NAMES[1]] and out[2].paused
    assert set(S.PROJECTION) >= set(FIELDS) | {"paused"}


def test_input_is_not_mutated():
    d = doc(2)
    before = dict(d)
    S.get_stage(d)
    assert d == before


def test_no_code_path_writes_a_stage_field_on_students():
    app_dir = Path(S.__file__).resolve().parents[1]
    offenders = []
    for p in app_dir.rglob("*.py"):
        if p.name in ("stage.py", "pipeline.py"):
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"""["']stage["']""", line) and re.search(r"\$set|students|insert|update", line):
                offenders.append(f"{p.name}:{n}")
    assert offenders == []


# ---------- integration ----------
@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    with TestClient(app) as c:
        yield c


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def stage_of(sid):
    return S.get_stage(db.get_db().students.find_one({"_id": sid}))


def no_stage_stored(sid):
    s = db.get_db().students.find_one({"_id": sid})
    assert not any(k in s for k in ("stage", "stage_since", "onboarding_stage", "status"))


def test_whole_flow_derives_the_stage_after_every_step_with_no_stage_write(client):
    timeutil.reset()
    sid = enroll_student("trial", "trial:st1", {"name": "Meera", "phone": "+919811112345", "email": "m@example.com"}, {"name": "Riya", "phone": ""}).student["_id"]
    s = stage_of(sid)
    assert s.stage == "Triggered" and s.since == db.get_db().students.find_one({"_id": sid})["created_at"].replace(tzinfo=UTC)
    no_stage_stored(sid)
    drain()
    s = stage_of(sid)
    assert s.stage == "Link sent" and s.since == db.get_db().students.find_one({"_id": sid})["link_sent_at"].replace(tzinfo=UTC)
    no_stage_stored(sid)
    timeutil.advance(hours=1)
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.post(url, data={"parent_name": "Meera", "student_name": "Riya", "student_phone": ""}).status_code == 200
    s = stage_of(sid)
    assert s.stage == "Form completed" and s.stuck_for() < 5                         # the instant after the form: APK not yet sent
    no_stage_stored(sid)
    drain()
    s = stage_of(sid)
    assert s.stage == "App link sent" and s.since == db.get_db().students.find_one({"_id": sid})["app_link_sent_at"].replace(tzinfo=UTC)
    no_stage_stored(sid)
    timeutil.advance(hours=3)
    assert 3 * 3600 <= stage_of(sid).stuck_for() < 3 * 3600 + 30                        # stuck duration follows the fast-forward clock
    assert client.post("/api/app/first-login", json={"student_id": str(sid)}, headers={"X-App-Secret": "dev_app_secret"}).status_code == 200
    s = stage_of(sid)
    assert s.stage == "Installed and logged in" and s.stuck_for() < 5 and s.inconsistent == []
    no_stage_stored(sid)
    db.get_db().students.update_one({"_id": sid}, {"$set": {"onboarding_completed_at": timeutil.now()}})
    s = stage_of(sid)
    assert s.stage == "Onboarded" and s.inconsistent == []
    no_stage_stored(sid)
    drain()
    no_stage_stored(sid)                                                              # workers/reminders never write one either
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": True}})
    assert stage_of(sid).stage == "Onboarded" and stage_of(sid).paused


# ---------- endpoint ----------
H = {"X-Admin-Password": "pw"}


def test_endpoint_requires_admin(client):
    assert client.get("/admin/api/students/stages").status_code == 401
    assert client.get("/admin/api/students/stages", headers={"X-App-Secret": "dev_app_secret"}).status_code == 401
    assert client.post("/admin/api/students/stages", headers=H).status_code == 405


def test_endpoint_lists_every_student_with_stage_stuck_paused_and_attention(client):
    timeutil.reset()
    a = enroll_student("trial", "trial:e1", {"name": "Pa", "phone": "+919811112345", "email": ""}, {"name": "Alice", "phone": ""}).student["_id"]
    b = enroll_student("trial", "trial:e2", {"name": "Pb", "phone": "+919810000000", "email": ""}, {"name": "Bobby", "phone": ""}).student["_id"]   # invalid parent phone
    drain()
    db.get_db().students.update_one({"_id": a}, {"$set": {"paused": True, "form_completed_at": timeutil.now()}})
    timeutil.advance(hours=30)
    r = client.get("/admin/api/students/stages", headers=H)
    assert r.status_code == 200
    body = r.json()
    rows = {x["student_id"]: x for x in body["students"]}
    assert set(rows) == {str(a), str(b)} and body["counts"]["Form completed"] == 1 and body["counts"]["Link sent"] == 1 and sum(body["counts"].values()) == 2
    ra, rb = rows[str(a)], rows[str(b)]
    assert ra["stage"] == "Form completed" and ra["stage_index"] == 2 and ra["paused"] is True and ra["student_name"] == "Alice"
    assert 29 * 3600 < ra["stuck_for_seconds"] < 31 * 3600 and ra["stuck"] is True and ra["inconsistent"] == []
    assert rb["stage"] == "Link sent" and rb["attention"] == ["delivery_failed"] and ra["attention"] == []
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT.*\+00:00", ra["stage_since"])
    assert not any(k in db.get_db().students.find_one({"_id": a}) for k in ("stage",))


def test_endpoint_flags_inconsistent_data_and_not_stuck_when_within_threshold(client):
    timeutil.reset()
    sid = enroll_student("trial", "trial:e3", {"name": "P", "phone": "+919811112345", "email": ""}, {"name": "Carl", "phone": ""}).student["_id"]
    db.get_db().students.update_one({"_id": sid}, {"$set": {"first_app_login_at": timeutil.now()}})
    row = client.get("/admin/api/students/stages", headers=H).json()["students"][0]
    assert row["stage"] == "Installed and logged in" and "form_completed_at" in row["inconsistent"] and row["stuck"] is False


def test_endpoint_empty_and_onboarded_never_stuck(client):
    timeutil.reset()
    empty = client.get("/admin/api/students/stages", headers=H).json()
    assert empty["students"] == [] and empty["counts"] == {n: 0 for n in NAMES}
    sid = enroll_student("trial", "trial:e4", {"name": "P", "phone": "+919811112345", "email": ""}, {"name": "Dee", "phone": ""}).student["_id"]
    db.get_db().students.update_one({"_id": sid}, {"$set": {"onboarding_completed_at": timeutil.now()}})
    timeutil.advance(hours=500)
    row = client.get("/admin/api/students/stages", headers=H).json()["students"][0]
    assert row["stage"] == "Onboarded" and row["stuck"] is False


def test_endpoint_query_count_does_not_grow_with_students(client, monkeypatch):
    timeutil.reset()
    for i in range(12):
        enroll_student("trial", f"trial:n{i}", {"name": "P", "phone": "+919811112345", "email": ""}, {"name": f"S{i}", "phone": ""})
    import app.services.pipeline as P
    calls = []
    class Wrap:
        def __init__(self, c): self.c = c
        def __getattr__(self, n): return getattr(self.c, n)
        def find(self, *a, **k):
            calls.append(1)
            return self.c.find(*a, **k)
    class DBW:
        def __init__(self, d): self.d = d
        def __getattr__(self, n): return Wrap(getattr(self.d, n)) if n == "students" else getattr(self.d, n)
    real_get = P.get_db
    monkeypatch.setattr(P, "get_db", lambda: DBW(real_get()))
    r = client.get("/admin/api/students/stages", headers=H)
    assert r.status_code == 200 and len(r.json()["students"]) == 12 and len(calls) == 1          # one students query for any number of rows
