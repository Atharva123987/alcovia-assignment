import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import form_reminders as FR
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.services.links import resolve_link
from app.workers import worker


class Crash(BaseException):
    pass


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    with TestClient(app) as c:
        yield c


def ist(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def set_now(dt):
    off = int((dt - timeutil.real_now()).total_seconds() * 1000)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": off}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def enroll(n=1, phone="+919811112345", email="meera@example.com", name="Riya", at=None, send_link=True):
    if at:
        set_now(at)
    sid = enroll_student("trial", f"trial:fr{n}", {"name": f"Parent{n}", "phone": phone, "email": email}, {"name": name, "phone": ""}).student["_id"]
    if send_link:
        drain()
    return sid


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def reminders(sid, n=None):
    pat = f"^form-reminder:{sid}:" + (f"{n}:" if n else "")
    return {r["idempotency_key"].split(":", 2)[2]: r for r in db.get_db().notifications.find({"idempotency_key": {"$regex": pat}})}


def job(sid, n):
    return db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:{n}"})


def at_ist(dt):
    return timeutil.to_ist(dt)


# ---------- scheduling ----------
def test_first_reminder_is_scheduled_when_link_is_sent(client):
    sid = enroll(at=ist(10))
    j = job(sid, 1)
    assert j["status"] == "pending" and j["run_at"] - student(sid)["link_sent_at"] == timedelta(hours=4)
    assert j["payload"] == {"student_id": str(sid), "n": 1}
    assert reminders(sid) == {}


def test_hook_is_idempotent_rerunning_link_job_does_not_duplicate(client):
    sid = enroll(at=ist(10))
    OL.send_onboarding_link(sid)
    OL.send_onboarding_link(sid)
    assert db.get_db().jobs.count_documents({"type": "form_reminder"}) == 1


def test_clock_advance_4h_gives_exactly_one_parent_and_one_cro_reminder(client):
    sid = enroll(at=ist(10))
    set_now(ist(13, 59))
    drain()
    assert reminders(sid) == {}                                   # not due yet
    set_now(ist(14, 1))
    drain(); drain()
    r = reminders(sid)
    assert set(r) == {"1:parent:phone", "1:parent:email", "1:cro"} and all(x["status"] == "delivered" for x in r.values())
    assert [c["channel"] for c in r["1:parent:phone"]["channels"]] == ["sms", "whatsapp"] and r["1:cro"]["recipient_role"] == "cro"
    assert "Reminder 1/6" in r["1:parent:phone"]["body"] and "Riya" in r["1:parent:phone"]["body"] and "Riya" in r["1:cro"]["body"]
    assert student(sid)["form_reminders_sent"] == 1
    drain(); drain()
    assert len(reminders(sid)) == 3                                # nothing more at the same instant


def test_reminder_due_at_22_ist_goes_out_at_08_ist_next_day(client):
    sid = enroll(at=ist(18))                                       # +4h = 22:00 IST: quiet
    assert at_ist(job(sid, 1)["run_at"]).replace(second=0, microsecond=0) == ist(8, 0, day=15)
    set_now(ist(23)); drain()
    set_now(datetime(2026, 12, 15, 7, 59, tzinfo=IST)); drain()
    assert reminders(sid) == {}                                    # nothing at night
    set_now(datetime(2026, 12, 15, 8, 1, tzinfo=IST)); drain(); drain()
    assert len(reminders(sid, 1)) == 3
    assert at_ist(student(sid)["last_form_reminder_at"]).hour == 8


def test_next_reminder_is_scheduled_from_actual_send_time_late_worker(client):
    sid = enroll(at=ist(10))
    set_now(ist(15, 30)); drain(); drain()                         # worker was late: due 14:00, ran 15:30
    j2 = job(sid, 2)
    assert j2["run_at"] - student(sid)["last_form_reminder_at"] == timedelta(hours=4)
    assert abs((at_ist(j2["run_at"]) - ist(19, 30)).total_seconds()) < 5


def test_next_reminder_falling_into_quiet_hours_is_pushed(client):
    sid = enroll(at=ist(10))
    set_now(ist(17)); drain(); drain()                             # sent 17:00 -> next due 21:00 -> 08:00
    assert at_ist(job(sid, 2)["run_at"]).replace(second=0, microsecond=0) == ist(8, 0, day=15)


def test_full_cadence_every_4_hours_until_max_then_stops(client, monkeypatch):
    called = []
    monkeypatch.setattr(FR, "on_reminders_exhausted", lambda s, kind="form": called.append((s["_id"], kind)))
    sid = enroll(at=ist(8, 5))
    t = ist(8, 5)
    for k in range(1, 8):
        t = t + timedelta(hours=4, minutes=1) if k > 1 else ist(12, 10)
        if timeutil.to_ist(t).hour >= 20 or timeutil.to_ist(t).hour < 8:
            t = (timeutil.to_ist(t) + timedelta(days=1 if timeutil.to_ist(t).hour >= 20 else 0)).replace(hour=8, minute=2)
        set_now(t); drain(); drain()
    assert student(sid)["form_reminders_sent"] == 6
    assert sorted({k.split(":")[0] for k in reminders(sid)}) == ["1", "2", "3", "4", "5", "6"] and len(reminders(sid)) == 18
    assert job(sid, 7) is None and called == [(sid, "form")]       # hook called once, nothing sent after the max-th


# ---------- stop conditions ----------
def test_no_reminder_after_form_completed(client):
    sid = enroll(at=ist(10))
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})   # submitted before it ran
    set_now(ist(14, 5)); drain(); drain()
    assert reminders(sid) == {} and job(sid, 1)["status"] == "done" and job(sid, 2) is None
    assert student(sid).get("form_reminders_sent", 0) == 0


def test_form_completed_after_first_reminder_stops_the_chain(client):
    sid = enroll(at=ist(10))
    set_now(ist(14, 5)); drain(); drain()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})
    set_now(ist(19, 0)); drain(); drain()
    assert len(reminders(sid)) == 3 and job(sid, 2)["status"] == "done"


def test_schedule_helper_returns_none_when_form_done(client):
    sid = enroll(at=ist(10))
    db.get_db().students.update_one({"_id": sid}, {"$set": {"form_completed_at": timeutil.now()}})
    assert FR.schedule_next_form_reminder(sid) is None


def test_paused_student_gets_nothing_and_nothing_is_rescheduled_then_resume_helper_rearms(client):
    sid = enroll(at=ist(10))
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": True}})
    set_now(ist(14, 5)); drain(); drain()
    s = student(sid)
    assert reminders(sid) == {} and job(sid, 1)["status"] == "done" and job(sid, 2) is None
    assert s["form_reminder_skipped_n"] == 1 and s.get("form_reminders_sent", 0) == 0
    # resume (task 27 will call this): unpause + re-arm
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": False}})
    run_at = FR.schedule_next_form_reminder(sid)
    assert at_ist(run_at) > ist(14, 5) and job(sid, 1)["status"] == "pending" and "form_reminder_skipped_n" not in student(sid)
    assert db.get_db().jobs.count_documents({"type": "form_reminder"}) == 1
    set_now(ist(19)); drain(); drain()
    assert len(reminders(sid, 1)) == 3 and student(sid)["form_reminders_sent"] == 1
    assert FR.schedule_next_form_reminder(sid) is not None and job(sid, 2) is not None


def test_resume_helper_does_not_touch_a_live_pending_job(client):
    sid = enroll(at=ist(10))
    before = job(sid, 1)["run_at"]
    FR.schedule_next_form_reminder(sid, base=ist(11))             # job 1 is pending: enqueue is a no-op, no re-arm
    assert job(sid, 1)["run_at"] == before


# ---------- idempotency / crash safety ----------
def test_rerunning_the_same_reminder_does_not_resend_or_double_count(client):
    sid = enroll(at=ist(10))
    set_now(ist(14, 5)); drain(); drain()
    rows_before = db.get_db().notifications.count_documents({})
    attempts = sum(len(r["attempt_log"]) for r in db.get_db().notifications.find())
    assert FR.run_form_reminder(sid, 1) == "sent" and FR.run_form_reminder(sid, 1) == "sent"
    db.get_db().jobs.update_one({"dedupe_key": f"form_reminder:{sid}:1"}, {"$set": {"status": "pending", "run_at": timeutil.now()}})
    drain(); drain()
    assert student(sid)["form_reminders_sent"] == 1
    assert db.get_db().notifications.count_documents({}) == rows_before
    assert sum(len(r["attempt_log"]) for r in db.get_db().notifications.find()) == attempts
    assert db.get_db().jobs.count_documents({"type": "form_reminder"}) == 2


def test_crash_after_sending_before_counting_then_restart_sends_once(client, monkeypatch):
    sid = enroll(at=ist(10))
    set_now(ist(14, 5))
    # crash the worker inside the handler right after the messages were queued, before the counter moves
    orig_schedule = FR.schedule_next_form_reminder
    def boom(*a, **k):
        raise Crash()
    monkeypatch.setattr(FR, "schedule_next_form_reminder", boom)
    with pytest.raises(Crash):
        worker.tick(worker_id="w1")
    assert student(sid)["form_reminders_sent"] == 1               # counted, next not yet scheduled
    assert job(sid, 1)["status"] == "running" and job(sid, 2) is None
    monkeypatch.setattr(FR, "schedule_next_form_reminder", orig_schedule)
    db.get_db().jobs.update_one({"dedupe_key": f"form_reminder:{sid}:1"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    drain(); drain()                                              # "new worker" over the same DB recovers the lease
    assert student(sid)["form_reminders_sent"] == 1 and len(reminders(sid)) == 3
    assert job(sid, 1)["status"] == "done" and job(sid, 2)["status"] == "pending"          # chain continues exactly once
    assert sum(len(r["attempt_log"]) for r in reminders(sid).values()) == 3


def test_crash_after_messages_queued_before_counter_does_not_duplicate(client, monkeypatch):
    sid = enroll(at=ist(10))
    set_now(ist(14, 5))
    real = FR._send
    def send_then_crash(*a, **k):
        real(*a, **k)
        raise Crash()
    monkeypatch.setattr(FR, "_send", send_then_crash)
    with pytest.raises(Crash):
        worker.tick(worker_id="w1")
    assert student(sid).get("form_reminders_sent", 0) == 0 and len(reminders(sid)) == 3
    monkeypatch.setattr(FR, "_send", real)
    db.get_db().jobs.update_one({"dedupe_key": f"form_reminder:{sid}:1"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    drain(); drain()
    assert student(sid)["form_reminders_sent"] == 1 and len(reminders(sid)) == 3
    assert sum(len(r["attempt_log"]) for r in reminders(sid).values()) == 3


def test_out_of_order_reminder_is_not_sent(client):
    sid = enroll(at=ist(10))
    assert FR.run_form_reminder(sid, 2) == "out_of_order" and reminders(sid) == {}


# ---------- settings ----------
def test_settings_change_affects_only_reminders_scheduled_afterwards(client):
    sid = enroll(at=ist(10))
    first_run_at = job(sid, 1)["run_at"]
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"reminder_interval_hours": 1}})
    assert job(sid, 1)["run_at"] == first_run_at                   # already scheduled: untouched
    set_now(ist(14, 5)); drain(); drain()
    assert len(reminders(sid, 1)) == 3
    assert job(sid, 2)["run_at"] - student(sid)["last_form_reminder_at"] == timedelta(hours=1)


def test_max_reminders_lowered_mid_flow_stops_without_sending(client):
    sid = enroll(at=ist(10))
    set_now(ist(14, 5)); drain(); drain()
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 1}})
    set_now(ist(19)); drain(); drain()
    assert len(reminders(sid)) == 3 and student(sid)["form_reminders_sent"] == 1


def test_max_reminders_of_one_exhausts_after_first(client, monkeypatch):
    called = []
    monkeypatch.setattr(FR, "on_reminders_exhausted", lambda s, kind="form": called.append(kind))
    sid = enroll(at=ist(10))
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 1}})
    set_now(ist(14, 5)); drain(); drain()
    assert called == ["form"] and job(sid, 2) is None and len(reminders(sid)) == 3 and "Reminder 1/1" in reminders(sid)["1:parent:phone"]["body"]


# ---------- link handling ----------
def test_reminder_reuses_the_link_already_sent_and_issues_no_new_token(client):
    sid = enroll(at=ist(10))
    first = OL.latest_sent_url(sid)
    set_now(ist(14, 5)); drain(); drain()
    r = reminders(sid)
    assert first in r["1:parent:phone"]["body"] and first in r["1:parent:email"]["body"]
    assert db.get_db().onboarding_links.count_documents({}) == 1 and resolve_link(first.rsplit("/", 1)[1]).status == "valid"
    assert "/onboard/" not in r["1:cro"]["body"]


def test_expired_link_gets_a_fresh_one_in_the_reminder_and_later_reminders_reuse_it(client):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"link_ttl_hours": 3}})
    sid = enroll(at=ist(10))
    old = OL.latest_sent_url(sid)
    set_now(ist(14, 5)); drain(); drain()                          # link (3h) expired at 13:00; reminder at 14:00
    r = reminders(sid)
    new = re.search(r"https?://\S+/onboard/[A-Za-z0-9_-]+", r["1:parent:phone"]["body"]).group(0)
    assert new != old and new in r["1:parent:email"]["body"]                       # both channels carry the SAME new URL
    assert resolve_link(new.rsplit("/", 1)[1]).status == "valid" and resolve_link(old.rsplit("/", 1)[1]).status == "invalid"
    assert client.get(new.replace("https://app.alcovia.test", "")).status_code == 200
    set_now(ist(15)); drain(); drain()                             # reminder 2 at 18:05: the 3h link is expired again -> new again
    assert db.get_db().onboarding_links.count_documents({"invalidated_at": None}) == 1


def test_reminder_2_reuses_new_link_while_it_is_still_valid(client):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"link_ttl_hours": 5}})
    sid = enroll(at=ist(8, 1))
    set_now(ist(12, 5)); drain(); drain()                          # old link (5h) expired at 13:01? no: still valid -> reused
    url1 = OL.latest_sent_url(sid)
    assert db.get_db().onboarding_links.count_documents({}) == 1
    set_now(ist(16, 10)); drain(); drain()                         # expired by now (13:01) -> fresh link
    url2 = OL.latest_sent_url(sid)
    assert url2 != url1 and db.get_db().onboarding_links.count_documents({}) == 2
    set_now(ist(19, 59)); drain(); drain()                         # 20:15 would be quiet; reminder 3 due ~20:10 -> pushed to 08:00, nothing yet
    assert OL.latest_sent_url(sid) == url2


# ---------- isolation / contacts ----------
def test_reminders_do_not_leak_other_students_data(client):
    a, b = enroll(1, name="Alice", at=ist(10)), enroll(2, name="Bobby")
    set_now(ist(14, 5)); drain(); drain()
    for sid, mine, theirs in ((a, "Alice", "Bobby"), (b, "Bobby", "Alice")):
        for r in reminders(sid).values():
            assert mine in r["body"] and theirs not in r["body"] and f"Parent{2 if sid == a else 1}" not in r["body"]
    assert OL.latest_sent_url(a) != OL.latest_sent_url(b)


def test_phone_only_and_email_only_parents(client):
    a, b = enroll(1, email="", at=ist(10)), enroll(2, phone="")
    set_now(ist(14, 5)); drain(); drain()
    assert set(reminders(a)) == {"1:parent:phone", "1:cro"} and set(reminders(b)) == {"1:parent:email", "1:cro"}


def test_invalid_phone_reminder_still_sends_email_and_flags_attention(client):
    from app.services.notify import attention_items
    sid = enroll(phone="+919810000000", at=ist(10))
    set_now(ist(14, 5)); drain(); drain()
    r = reminders(sid)
    assert r["1:parent:phone"]["status"] == "failed" and r["1:parent:email"]["status"] == "delivered" and r["1:cro"]["status"] == "delivered"
    assert student(sid)["form_reminders_sent"] == 1 and job(sid, 2) is not None
    assert any(i["idempotency_key"].startswith(f"form-reminder:{sid}:1") for i in attention_items(sid))


def test_unknown_student_raises(client):
    from bson import ObjectId
    with pytest.raises(LookupError):
        FR.run_form_reminder(ObjectId(), 1)
    with pytest.raises(LookupError):
        FR.schedule_next_form_reminder(ObjectId())
