import threading

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.main import app
from app.services import app_events
from app.services.enrollment import enroll_student
from app.workers import worker

AH = {"X-App-Secret": "dev_app_secret"}
ADMIN = {"X-Admin-Password": "pw"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.delenv("APP_SHARED_SECRET", raising=False)
    with TestClient(app) as c:
        yield c


def mk(n=1, name="Riya"):
    return enroll_student("trial", f"trial:ap{n}", {"name": f"P{n}", "phone": "+919811112345", "email": ""}, {"name": name, "phone": ""}).student["_id"]


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def events(sid=None, type_=None):
    q = {k: v for k, v in (("student_id", sid), ("type", type_)) if v is not None}
    return list(db.get_db().app_events.find(q))


def login(client, sid, headers=AH, **extra):
    return client.post("/api/app/first-login", json={"student_id": str(sid), **extra}, headers=headers)


def test_first_login_records_the_fact_and_one_event_row(client):
    sid = mk()
    r = login(client, sid, device="Pixel 7 / Android 14")
    assert r.status_code == 200 and r.json() == {"first_login": True, "onboarding_required": True}
    s = student(sid)
    assert s["first_app_login_at"] is not None and abs((s["first_app_login_at"] - timeutil.now()).total_seconds()) < 30
    ev = events(sid, "first_login")
    assert len(ev) == 1 and ev[0]["at"] == s["first_app_login_at"] and ev[0]["device"] == "Pixel 7 / Android 14"
    assert not any(k in s for k in ("stage", "status", "onboarding_stage"))          # stage is derived later, never stored


def test_second_call_keeps_first_timestamp_and_one_row(client):
    sid = mk()
    login(client, sid)
    first = student(sid)["first_app_login_at"]
    r = login(client, sid, device="other phone")
    assert r.status_code == 200 and r.json()["first_login"] is False
    assert student(sid)["first_app_login_at"] == first and len(events(sid)) == 1 and events(sid)[0]["device"] is None


def test_ten_concurrent_calls_one_winner_one_row(client):
    sid = mk()
    out = []
    ts = [threading.Thread(target=lambda: out.append(login(client, sid))) for _ in range(10)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert all(r.status_code == 200 for r in out)
    assert [r.json()["first_login"] for r in out].count(True) == 1
    assert len(events(sid, "first_login")) == 1


def test_missing_or_wrong_secret_is_401_and_writes_nothing(client):
    sid = mk()
    for h in ({}, {"X-App-Secret": ""}, {"X-App-Secret": "nope"}, {"X-App-Secret": "dev_app_secret "}, {"x-app-secret": "DEV_APP_SECRET"}):
        assert login(client, sid, headers=h).status_code == 401
        assert client.post("/api/app/installed", json={"student_id": str(sid)}, headers=h).status_code == 401
    assert student(sid).get("first_app_login_at") is None and events() == []


def test_secrets_are_not_interchangeable(client):
    sid = mk()
    assert login(client, sid, headers=ADMIN).status_code == 401                          # the admin password does not unlock the app API
    assert login(client, sid, headers={"X-App-Secret": "pw"}).status_code == 401
    assert client.get("/admin/ping", headers=AH).status_code == 401                      # the app secret does not unlock admin
    assert client.get("/admin/settings", headers={"X-App-Secret": "dev_app_secret"}).status_code == 401
    assert client.post("/admin/dev/simulate-first-login", json={"student_id": str(sid)}, headers=AH).status_code == 401
    assert student(sid).get("first_app_login_at") is None


def test_configured_secret_replaces_the_dev_default(client, monkeypatch):
    monkeypatch.setenv("APP_SHARED_SECRET", "s3cret-from-env")
    sid = mk()
    assert login(client, sid).status_code == 401
    assert login(client, sid, headers={"X-App-Secret": "s3cret-from-env"}).status_code == 200


def test_unknown_student_404_and_invalid_id_422(client):
    assert login(client, ObjectId()).status_code == 404
    for bad in ("abc", "", "123", "g" * 24, "a" * 25, "{'$ne': 1}"):
        assert client.post("/api/app/first-login", json={"student_id": bad}, headers=AH).status_code == 422
    for body in ({}, {"student_id": None}, {"student_id": 5}, {"student_id": {"$ne": ""}}, {"student_id": ["a"]}):
        assert client.post("/api/app/first-login", json=body, headers=AH).status_code == 422
    assert client.post("/api/app/first-login", content="not json", headers={**AH, "content-type": "application/json"}).status_code == 422
    assert client.post("/api/app/first-login", json={"student_id": str(ObjectId()), "device": "x" * 201}, headers=AH).status_code == 422
    assert events() == [] and db.get_db().students.count_documents({"first_app_login_at": {"$ne": None}}) == 0


def test_student_id_of_one_student_never_changes_another(client):
    a, b = mk(1, "Alice"), mk(2, "Bobby")
    login(client, a)
    assert student(a)["first_app_login_at"] is not None and student(b).get("first_app_login_at") is None
    assert [e["student_id"] for e in events()] == [a]
    login(client, b)
    assert len(events()) == 2 and {e["student_id"] for e in events()} == {a, b}


def test_login_before_the_form_is_recorded_without_side_effects(client):
    sid = mk()
    before_jobs = db.get_db().jobs.count_documents({})
    before_notes = db.get_db().notifications.count_documents({})
    assert login(client, sid).status_code == 200
    s = student(sid)
    assert s["first_app_login_at"] is not None and s.get("form_completed_at") is None and s.get("app_link_sent_at") is None
    assert db.get_db().jobs.count_documents({}) == before_jobs and db.get_db().notifications.count_documents({}) == before_notes
    worker.tick()
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^(escalation|app-link)"}}) == 0


def test_onboarding_required_flag_follows_onboarding_completion(client):
    sid = mk()
    assert login(client, sid).json()["onboarding_required"] is True
    db.get_db().students.update_one({"_id": sid}, {"$set": {"onboarding_completed_at": timeutil.now()}})
    r = login(client, sid)
    assert r.json() == {"first_login": False, "onboarding_required": False}


def test_installed_ping_is_idempotent_and_separate(client):
    sid = mk()
    r = client.post("/api/app/installed", json={"student_id": str(sid)}, headers=AH)
    assert r.json() == {"first_open": True}
    assert client.post("/api/app/installed", json={"student_id": str(sid)}, headers=AH).json() == {"first_open": False}
    s = student(sid)
    assert s["first_app_open_at"] is not None and s.get("first_app_login_at") is None and len(events(sid, "installed")) == 1
    assert client.post("/api/app/installed", json={"student_id": str(ObjectId())}, headers=AH).status_code == 404
    login(client, sid)
    assert len(events(sid)) == 2


def test_event_row_is_repaired_if_a_crash_lost_it(client):
    sid = mk()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"first_app_login_at": timeutil.now()}})   # student updated, event never written
    assert events(sid) == []
    r = login(client, sid)
    assert r.json()["first_login"] is False and len(events(sid, "first_login")) == 1
    assert events(sid)[0]["at"] == student(sid)["first_app_login_at"]


def test_unique_index_blocks_duplicate_event_rows(client):
    from pymongo.errors import DuplicateKeyError
    sid = mk()
    login(client, sid)
    with pytest.raises(DuplicateKeyError):
        db.get_db().app_events.insert_one({"student_id": sid, "type": "first_login", "at": timeutil.now()})


def test_admin_simulator_calls_the_same_service(client):
    sid = mk()
    assert client.post("/admin/dev/simulate-first-login", json={"student_id": str(sid)}).status_code == 401
    r = client.post("/admin/dev/simulate-first-login", json={"student_id": str(sid)}, headers=ADMIN)
    assert r.status_code == 200 and r.json() == {"first_login": True, "onboarding_required": True}
    assert client.post("/admin/dev/simulate-first-login", json={"student_id": str(sid)}, headers=ADMIN).json()["first_login"] is False
    assert len(events(sid)) == 1 and student(sid)["first_app_login_at"] is not None
    assert client.post("/admin/dev/simulate-first-login", json={"student_id": str(ObjectId())}, headers=ADMIN).status_code == 404
    assert client.post("/admin/dev/simulate-first-login", json={"student_id": "zzz"}, headers=ADMIN).status_code == 422


def test_service_function_directly_unknown_student(client):
    with pytest.raises(LookupError):
        app_events.record_first_login(ObjectId())
    assert events() == []
