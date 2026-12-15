import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import app_link as AL
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.services.notify import attention_items
from app.workers import worker

APK = "https://alcovia.example/app.apk"


class Crash(BaseException):
    pass


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    with TestClient(app) as c:
        yield c


def set_now(dt):
    off = int((dt - timeutil.real_now()).total_seconds() * 1000)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": off}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def enroll(n=1, name="Riya", phone="+919811112345", email="m@example.com", student_phone=""):
    sid = enroll_student("trial", f"trial:al{n}", {"name": f"Parent{n}", "phone": phone, "email": email}, {"name": name, "phone": student_phone}).student["_id"]
    drain()
    return sid


def submit(client, sid, **over):
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    data = {"parent_name": f"Parent{over.pop('n', 1)}", "student_name": over.pop("student_name", "Riya"), "student_phone": over.pop("student_phone", ""), "preferred_language": ""}
    r = client.post(url, data=data)
    assert r.status_code == 200
    drain()


def rows(sid):
    return {r["idempotency_key"].split(":", 2)[2]: r for r in db.get_db().notifications.find({"idempotency_key": {"$regex": f"^app-link:{sid}:"}})}


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def test_form_submit_with_student_number_sends_parent_student_and_cro_messages(client):
    sid = enroll()
    submit(client, sid, student_phone="+919822223456")
    r = rows(sid)
    assert set(r) == {"parent", "student", "cro"} and all(x["status"] == "delivered" for x in r.values())
    assert [c["channel"] for c in r["parent"]["channels"]] == ["sms", "whatsapp"] and r["parent"]["channels"][0]["to"] == "+919811112345"
    assert [c["channel"] for c in r["student"]["channels"]] == ["sms", "whatsapp"] and r["student"]["channels"][0]["to"] == "+919822223456"
    assert r["parent"]["recipient_role"] == "parent" and r["student"]["recipient_role"] == "student" and r["cro"]["recipient_role"] == "cro"
    assert APK in r["parent"]["body"] and APK in r["student"]["body"] and "Riya" in r["parent"]["body"] and "Parent1" in r["parent"]["body"]
    assert "Hi Riya" in r["student"]["body"] and "Parent1" not in r["student"]["body"]       # clearly addressed to the right person
    assert "Form completed" in r["cro"]["body"] and "app link sent" in r["cro"]["body"].lower() and APK not in r["cro"]["body"]
    assert student(sid)["app_link_sent_at"] is not None
    assert db.get_db().jobs.find_one({"type": "send_app_link"})["status"] == "done"


def test_no_student_number_gives_exactly_parent_and_cro(client):
    sid = enroll()
    submit(client, sid)
    assert set(rows(sid)) == {"parent", "cro"} and student(sid)["app_link_sent_at"] is not None
    assert db.get_db().jobs.find_one({"type": "send_app_link"})["last_error"] is None


def test_parent_with_only_email_gets_the_apk_by_email(client):
    sid = enroll(phone="")
    submit(client, sid)
    r = rows(sid)
    assert [c["channel"] for c in r["parent"]["channels"]] == ["email"] and r["parent"]["status"] == "delivered" and APK in r["parent"]["body"]


def test_running_the_job_twice_adds_no_rows_and_keeps_app_link_sent_at(client):
    sid = enroll()
    submit(client, sid, student_phone="+919822223456")
    first = student(sid)["app_link_sent_at"]
    n_rows, n_attempts = db.get_db().notifications.count_documents({}), sum(len(r["attempt_log"]) for r in db.get_db().notifications.find())
    AL.send_app_link(sid)
    AL.send_app_link(sid)
    db.get_db().jobs.update_one({"type": "send_app_link"}, {"$set": {"status": "pending", "run_at": timeutil.now()}})
    drain()
    assert db.get_db().notifications.count_documents({}) == n_rows and student(sid)["app_link_sent_at"] == first
    assert sum(len(r["attempt_log"]) for r in db.get_db().notifications.find()) == n_attempts


def test_invalid_student_number_fails_visibly_without_blocking_parent_and_cro(client):
    sid = enroll()
    submit(client, sid, student_phone="+919810000000")           # ends 0000 = invalid number in the mock
    r = rows(sid)
    assert r["student"]["status"] == "failed" and r["parent"]["status"] == "delivered" and r["cro"]["status"] == "delivered"
    items = [i for i in attention_items(sid) if i["idempotency_key"] == f"app-link:{sid}:student"]
    assert items and items[0]["problem"] == "delivery_failed"
    assert student(sid)["app_link_sent_at"] is not None


def test_invalid_parent_number_does_not_block_student_and_cro(client):
    sid = enroll(phone="+919810000000", email="")
    submit(client, sid, student_phone="+919822223456")
    r = rows(sid)
    assert r["parent"]["status"] == "failed" and r["student"]["status"] == "delivered" and r["cro"]["status"] == "delivered"
    assert any(i["idempotency_key"] == f"app-link:{sid}:parent" for i in attention_items(sid))


def test_one_message_failing_to_queue_does_not_stop_the_others_and_retry_completes(client, monkeypatch):
    sid = enroll()
    real = AL.notify
    def flaky(student_id, recipient, kind, template, key, **kw):
        if recipient == "parent":
            raise RuntimeError("db hiccup")
        return real(student_id, recipient, kind, template, key, **kw)
    monkeypatch.setattr(AL, "notify", flaky)
    with pytest.raises(RuntimeError):
        AL.send_app_link(sid)
    assert set(rows(sid)) == {"cro"} and student(sid).get("app_link_sent_at") is None
    monkeypatch.undo()
    AL.send_app_link(sid)
    drain()
    assert set(rows(sid)) == {"parent", "cro"} and student(sid)["app_link_sent_at"] is not None
    assert sum(len(r["attempt_log"]) for r in rows(sid).values()) == 2


def test_crash_after_first_notify_then_rerun_sends_each_message_once(client, monkeypatch):
    sid = enroll()
    real, calls = AL.notify, []
    def crash_after_first(*a, **k):
        out = real(*a, **k)
        calls.append(1)
        raise Crash()
    monkeypatch.setattr(AL, "notify", crash_after_first)
    with pytest.raises(Crash):
        AL.send_app_link(sid)
    assert set(rows(sid)) == {"parent"}
    monkeypatch.undo()
    AL.send_app_link(sid)
    drain()
    assert set(rows(sid)) == {"parent", "cro"} and all(len(r["attempt_log"]) == 1 for r in rows(sid).values())


def test_worker_crash_mid_job_lease_recovery(client, monkeypatch):
    sid = enroll(student_phone="+919822223456")
    # the submit queues the job; crash the worker on the 2nd message
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    client.post(url, data={"parent_name": "Parent1", "student_name": "Riya", "student_phone": "+919822223456", "preferred_language": ""})
    real, n = AL.notify, []
    def crash_second(*a, **k):
        n.append(1)
        if len(n) == 2:
            raise Crash()
        return real(*a, **k)
    monkeypatch.setattr(AL, "notify", crash_second)
    with pytest.raises(Crash):
        worker.tick()
    monkeypatch.undo()
    db.get_db().jobs.update_one({"type": "send_app_link"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    drain()
    r = rows(sid)
    assert set(r) == {"parent", "student", "cro"} and all(len(x["attempt_log"]) == 1 for x in r.values())
    assert db.get_db().jobs.find_one({"type": "send_app_link"})["status"] == "done"


def test_unknown_student_fails_clearly(client):
    from bson import ObjectId
    from app.workers import queue
    ghost = ObjectId()
    with pytest.raises(LookupError, match="not found"):
        AL.send_app_link(ghost)
    queue.enqueue("send_app_link", f"send_app_link:{ghost}", payload={"student_id": str(ghost)})
    worker.tick()
    j = db.get_db().jobs.find_one({"dedupe_key": f"send_app_link:{ghost}"})
    assert j["status"] != "done" and "not found" in j["last_error"] and db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^app-link"}}) == 0


def test_no_cross_student_leakage(client):
    a, b = enroll(1, "Alice"), enroll(2, "Bobby")
    submit(client, a, n=1, student_name="Alice", student_phone="+919822223456")
    submit(client, b, n=2, student_name="Bobby", student_phone="+919833334567")
    for sid, mine, theirs, tp in ((a, "Alice", "Bobby", "+919833334567"), (b, "Bobby", "Alice", "+919822223456")):
        for r in rows(sid).values():
            assert mine in r["body"] and theirs not in r["body"] and tp not in r["body"]
    assert "Parent2" not in rows(a)["parent"]["body"] and "Parent1" not in rows(b)["parent"]["body"]


def test_apk_url_setting_change_is_used_by_the_next_message(client):
    a = enroll(1)
    submit(client, a, n=1)
    assert APK in rows(a)["parent"]["body"]
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"apk_url": "https://cdn.test/v2.apk"}})
    b = enroll(2)
    submit(client, b, n=2)
    assert "https://cdn.test/v2.apk" in rows(b)["parent"]["body"] and "alcovia.example" not in rows(b)["parent"]["body"]
    assert APK in rows(a)["parent"]["body"]                          # messages already sent keep what was sent


def test_goes_out_immediately_in_quiet_hours_and_ignores_pause(client):
    set_now(datetime(2026, 12, 14, 22, 30, tzinfo=IST))
    sid = enroll()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": True}})
    submit(client, sid, student_phone="+919822223456")
    assert {r["status"] for r in rows(sid).values()} == {"delivered"} and len(rows(sid)) == 3


def test_stage_is_a_derived_fact_not_a_column(client):
    sid = enroll()
    submit(client, sid)
    assert not any(k in student(sid) for k in ("stage", "status", "onboarding_stage"))


def test_end_to_end_payment_link_form_apk_and_pending_reminder_ends_quietly(client):
    set_now(datetime(2026, 12, 14, 10, 0, tzinfo=IST))
    assert client.post("/admin/dev/simulate-payment", headers={"X-Admin-Password": "pw"}).status_code == 200
    drain()
    sid = db.get_db().students.find_one()["_id"]
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": f"^onboard-link:{sid}"}}) == 3
    assert db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"})["status"] == "pending"
    url = OL.latest_sent_url(sid)
    path = "/onboard/" + url.rsplit("/", 1)[1]
    assert client.get(path).status_code == 200
    r = client.post(path, data={"parent_name": "Demo Parent", "student_name": "Demo Student", "student_phone": "+919822223456", "preferred_language": "en"})
    assert r.status_code == 200
    drain()
    assert set(rows(sid)) == {"parent", "student", "cro"} and all(x["status"] == "delivered" for x in rows(sid).values())
    NOT_INSTALL = {"idempotency_key": {"$not": {"$regex": "^install-reminder"}}}   # install reminders (task 18) legitimately start now
    before = db.get_db().notifications.count_documents(NOT_INSTALL)
    set_now(datetime(2026, 12, 14, 14, 30, tzinfo=IST))
    drain()
    assert db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"})["status"] == "done"
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^form-reminder"}}) == 0
    assert db.get_db().notifications.count_documents(NOT_INSTALL) == before
