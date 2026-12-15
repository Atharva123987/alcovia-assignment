from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import escalation as E
from app.services import form_reminders as FR
from app.services import reminders as R
from app.services.enrollment import enroll_student
from app.services.notify import attention_items, student_needs_attention
from app.workers import worker


class Crash(BaseException):
    pass


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with TestClient(app) as c:
        yield c


def set_now(dt):
    off = int((dt - timeutil.real_now()).total_seconds() * 1000)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": off}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def enroll(n=1, name="Riya"):
    set_now(datetime(2026, 12, 14, 10, 0, tzinfo=IST))
    sid = enroll_student("trial", f"trial:es{n}", {"name": f"Parent{n}", "phone": "+919811112345", "email": "meera@example.com"}, {"name": name, "phone": ""}).student["_id"]
    drain()
    return sid


def run_reminders(sid, steps=12):
    """Advance the clock job by job until no reminder job is pending."""
    for _ in range(steps):
        j = db.get_db().jobs.find_one({"type": "form_reminder", "status": "pending"}, sort=[("run_at", 1)])
        if j is None:
            return
        set_now(max(j["run_at"], timeutil.now()) + timedelta(minutes=1))
        drain(); drain()


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def esc_rows(sid):
    return list(db.get_db().notifications.find({"idempotency_key": {"$regex": f"^escalation:{sid}:"}}))


def reminder_rows(sid):
    return list(db.get_db().notifications.find({"idempotency_key": {"$regex": f"^form-reminder:{sid}:"}}))


def test_after_max_reminders_exactly_one_cro_escalation_and_no_more_parent_reminders(client):
    sid = enroll()
    run_reminders(sid)
    assert student(sid)["form_reminders_sent"] == 6
    rows = esc_rows(sid)
    assert len(rows) == 1 and rows[0]["idempotency_key"] == f"escalation:{sid}:form" and rows[0]["recipient_role"] == "cro" and rows[0]["status"] == "delivered"
    assert len(reminder_rows(sid)) == 18 and not any(r["idempotency_key"].split(":")[2] == "7" for r in reminder_rows(sid))   # (a bare "7:" also matched ids ending in 7)
    assert db.get_db().jobs.count_documents({"type": "form_reminder"}) == 6
    fact = student(sid)["escalations"]["form"]
    assert fact["reminders_sent"] == 6 and fact["at"] is not None
    set_now(timeutil.now() + timedelta(days=10)); drain(); drain()               # nothing ever more
    assert len(esc_rows(sid)) == 1 and len(reminder_rows(sid)) == 18


def test_escalation_body_has_student_parent_contact_stuck_time_and_no_leakage(client):
    other = enroll(2, name="Zed")
    sid = enroll(1, name="Alice")
    run_reminders(sid)
    body = esc_rows(sid)[0]["body"]
    assert "Alice" in body and "Parent1" in body and "+919811112345" in body and "meera@example.com" in body and "6 reminders" in body
    assert "Zed" not in body and "Parent2" not in body and "/onboard/" not in body
    assert "day" in body or "hour" in body                          # how long they have been stuck
    assert len(esc_rows(other)) == 1 and "Zed" in esc_rows(other)[0]["body"] and "Alice" not in esc_rows(other)[0]["body"]   # each CRO message only has its own student


def test_student_appears_in_attention_data_as_parent_unresponsive(client):
    sid = enroll()
    assert not student_needs_attention(sid) and attention_items(sid) == []
    run_reminders(sid)
    items = attention_items(sid)
    assert [(i["problem"], i["reasons"], i["kind"], i["student_id"]) for i in items] == [("parent_unresponsive", ["form"], "form", sid)]
    assert student_needs_attention(sid)
    assert [i["student_id"] for i in attention_items()] == [sid]


def test_attention_clears_when_the_form_is_completed_later(client):
    sid = enroll()
    run_reminders(sid)
    assert student_needs_attention(sid)
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})
    assert not student_needs_attention(sid) and attention_items(sid) == []
    assert "form" in student(sid)["escalations"]                    # the fact stays; only the derived flag clears


def test_hook_called_twice_sends_one_escalation_and_writes_the_fact_once(client):
    sid = enroll()
    run_reminders(sid)
    at = student(sid)["escalations"]["form"]["at"]
    assert R.on_reminders_exhausted(student(sid), "form") is None and E.escalate(sid, "form") == "already"
    assert len(esc_rows(sid)) == 1 and student(sid)["escalations"]["form"]["at"] == at


def test_rerunning_the_last_reminder_job_does_not_escalate_again(client):
    sid = enroll()
    run_reminders(sid)
    j = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:6"})
    db.get_db().jobs.update_one({"_id": j["_id"]}, {"$set": {"status": "pending", "run_at": timeutil.now()}})
    drain(); drain()
    assert len(esc_rows(sid)) == 1 and len(reminder_rows(sid)) == 18 and student(sid)["form_reminders_sent"] == 6


def test_crash_after_escalation_notify_before_fact_write_sends_no_second_message(client, monkeypatch):
    sid = enroll()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_reminders_sent": 5}})
    real = E.notify
    def notify_then_crash(*a, **k):
        real(*a, **k)
        raise Crash()
    monkeypatch.setattr(E, "notify", notify_then_crash)
    with pytest.raises(Crash):
        E.escalate(sid, "form")
    assert len(esc_rows(sid)) == 1 and "escalations" not in student(sid) and not student_needs_attention(sid)
    monkeypatch.setattr(E, "notify", real)
    assert E.escalate(sid, "form") == "sent"                       # the retry completes the fact...
    assert len(esc_rows(sid)) == 1 and student(sid)["escalations"]["form"]["reminders_sent"] == 5     # ...without a second message
    drain()
    assert len(esc_rows(sid)) == 1 and sum(len(r["attempt_log"]) for r in esc_rows(sid)) == 1


def test_escalation_failing_to_queue_is_not_lost_the_job_retries(client, monkeypatch):
    sid = enroll()
    real = E.notify
    calls = []
    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        return real(*a, **k)
    monkeypatch.setattr(E, "notify", flaky)
    run_reminders(sid, steps=6)
    j = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:6"})
    assert j["status"] == "pending" and "db hiccup" in j["last_error"] and student(sid)["form_reminders_sent"] == 6
    assert esc_rows(sid) == [] and "escalations" not in student(sid)                 # nothing marked until it actually went out
    set_now(timeutil.now() + timedelta(hours=1)); drain(); drain()                    # backoff passes, the job retries
    assert len(esc_rows(sid)) == 1 and "form" in student(sid)["escalations"] and len(reminder_rows(sid)) == 18


def test_cro_delivery_failure_is_visible_in_attention_and_retried_by_notify(client):
    sid = enroll()
    cro = student(sid)["cro_id"]
    db.get_db().cros.update_one({"code": cro}, {"$set": {"phone": "+919810000000", "email": "x@bounce.test"}})
    run_reminders(sid)
    assert esc_rows(sid)[0]["status"] == "failed"
    kinds = {i["problem"] for i in attention_items(sid)}
    assert kinds == {"delivery_failed", "parent_unresponsive"}


def test_form_completed_concurrently_means_no_escalation(client):
    sid = enroll()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_reminders_sent": 5}})
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})
    assert E.escalate(sid, "form") == "resolved" and esc_rows(sid) == [] and "escalations" not in student(sid)


def test_completed_between_last_reminder_send_and_escalation(client, monkeypatch):
    sid = enroll()
    run_reminders(sid, steps=5)                                        # 5 reminders sent
    j = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:6"})
    set_now(max(j["run_at"], timeutil.now()) + timedelta(minutes=1))
    real = R.on_reminders_exhausted
    def complete_then_hook(s, kind="form"):
        db.get_db().students.update_one({"_id": s["_id"]}, {"$set": {"form_completed_at": timeutil.now()}})
        real(s, kind)
    monkeypatch.setattr(R, "on_reminders_exhausted", complete_then_hook)
    drain(); drain()
    assert student(sid)["form_reminders_sent"] == 6 and esc_rows(sid) == [] and not student_needs_attention(sid)


# ---------- settings ----------
def test_max_reminders_lowered_mid_flow_escalates_on_next_check(client):
    sid = enroll()
    run_reminders(sid, steps=3)
    assert student(sid)["form_reminders_sent"] == 3 and esc_rows(sid) == []
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 3}})
    run_reminders(sid)
    assert student(sid)["form_reminders_sent"] == 3 and len(esc_rows(sid)) == 1 and student(sid)["escalations"]["form"]["reminders_sent"] == 3
    assert len(reminder_rows(sid)) == 9


def test_max_reminders_raised_after_escalation_does_not_resume_reminders(client):
    sid = enroll()
    run_reminders(sid)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 10}})
    assert FR.schedule_next_form_reminder(sid) is None             # incl. the task-27 resume helper
    assert FR.run_form_reminder(sid, 7) == "escalated"
    set_now(timeutil.now() + timedelta(days=3)); drain(); drain()
    assert len(reminder_rows(sid)) == 18 and len(esc_rows(sid)) == 1


def test_max_reminders_raised_before_reaching_it_delays_escalation(client):
    sid = enroll()
    run_reminders(sid, steps=4)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 8}})
    run_reminders(sid)
    assert student(sid)["form_reminders_sent"] == 8 and len(esc_rows(sid)) == 1 and student(sid)["escalations"]["form"]["reminders_sent"] == 8


def test_max_reminders_of_one(client):
    sid = enroll()
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 1}})
    run_reminders(sid)
    assert len(reminder_rows(sid)) == 3 and len(esc_rows(sid)) == 1


# ---------- generic kind ----------
def test_install_kind_through_the_generic_function(client):
    sid = enroll()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"install_reminders_sent": 6, "app_link_sent_at": timeutil.now() - timedelta(hours=50)}})
    assert E.escalate(sid, "install") == "sent" and E.escalate(sid, "install") == "already"
    drain()
    rows = [r for r in esc_rows(sid) if r["idempotency_key"].endswith(":install")]
    assert len(rows) == 1 and "has not logged in to the app after 6 reminders" in rows[0]["body"] and "2 days 2 hours" in rows[0]["body"]
    assert student(sid)["escalations"]["install"]["reminders_sent"] == 6
    assert [i["kind"] for i in attention_items(sid)] == ["install"]
    db.get_db().students.update_one({"_id": sid}, {"$set": {"first_app_login_at": timeutil.now()}})
    assert not student_needs_attention(sid)
    assert E.escalate(sid, "install") == "resolved"                 # app logged in: nothing more to escalate


def test_form_and_install_escalations_are_independent(client):
    sid = enroll()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_reminders_sent": 6, "install_reminders_sent": 6}})
    E.escalate(sid, "form"); E.escalate(sid, "install")
    assert {i["kind"] for i in attention_items(sid)} == {"form", "install"} and len(esc_rows(sid)) == 2
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})
    assert [i["kind"] for i in attention_items(sid)] == ["install"]


def test_unknown_kind_and_unknown_student(client):
    from bson import ObjectId
    sid = enroll()
    with pytest.raises(ValueError):
        E.escalate(sid, "nope")
    with pytest.raises(LookupError):
        E.escalate(ObjectId(), "form")


def test_humanize():
    h = E.humanize
    assert h(timedelta(minutes=5)) == "5 min" and h(timedelta(hours=3, minutes=10)) == "3 hours 10 min"
    assert h(timedelta(hours=1)) == "1 hour 0 min" and h(timedelta(days=1)) == "1 day 0 hours" and h(timedelta(days=2, hours=3)) == "2 days 3 hours"
    assert h(timedelta(seconds=-5)) == "0 min"
