import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import install_reminders as IR
from app.services import onboarding_link as OL
from app.services import reminders as R
from app.services.enrollment import enroll_student
from app.services.notify import attention_items, student_needs_attention
from app.workers import worker

AH = {"X-App-Secret": "dev_app_secret"}


class Crash(BaseException):
    pass


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    monkeypatch.delenv("APP_SHARED_SECRET", raising=False)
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


def enroll(client, n=1, name="Riya", at=ist(10), student_phone="+919822223456", phone="+919811112345"):
    """Enrol, send the link, submit the form: APK messages go out at `at`; install reminder 1 is then pending."""
    set_now(at)
    sid = enroll_student("trial", f"trial:ir{n}", {"name": f"Parent{n}", "phone": phone, "email": "m@example.com"}, {"name": name, "phone": ""}).student["_id"]
    drain()
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    r = client.post(url, data={"parent_name": f"Parent{n}", "student_name": name, "student_phone": student_phone})
    assert r.status_code == 200
    drain()
    return sid


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def inst(sid, n=None):
    pat = f"^install-reminder:{sid}:" + (f"{n}:" if n else "")
    return {r["idempotency_key"].split(":", 2)[2]: r for r in db.get_db().notifications.find({"idempotency_key": {"$regex": pat}})}


def job(sid, n):
    return db.get_db().jobs.find_one({"dedupe_key": f"install_reminder:{sid}:{n}"})


def login(client, sid):
    return client.post("/api/app/first-login", json={"student_id": str(sid)}, headers=AH)


def run_all(sid, steps=12):
    for _ in range(steps):
        j = db.get_db().jobs.find_one({"type": "install_reminder", "status": "pending"}, sort=[("run_at", 1)])
        if j is None:
            return
        set_now(max(j["run_at"], timeutil.now()) + timedelta(minutes=1))
        drain(); drain()


# ---------- scheduling / sending ----------
def test_first_install_reminder_is_scheduled_when_the_apk_link_is_sent(client):
    sid = enroll(client)
    j = job(sid, 1)
    assert j["status"] == "pending" and j["run_at"] - student(sid)["app_link_sent_at"] == timedelta(hours=4) and j["payload"] == {"student_id": str(sid), "n": 1}
    assert inst(sid) == {}


def test_4h_after_the_apk_link_parent_student_and_cro_get_one_install_reminder_each(client):
    sid = enroll(client)
    set_now(ist(13, 59)); drain()
    assert inst(sid) == {}
    set_now(ist(14, 1)); drain(); drain()
    r = inst(sid)
    assert set(r) == {"1:parent:phone", "1:parent:email", "1:student", "1:cro"} and all(x["status"] == "delivered" for x in r.values())
    assert [c["channel"] for c in r["1:parent:phone"]["channels"]] == ["sms", "whatsapp"] and r["1:student"]["channels"][0]["to"] == "+919822223456"
    assert r["1:parent:phone"]["recipient_role"] == "parent" and r["1:student"]["recipient_role"] == "student" and r["1:cro"]["recipient_role"] == "cro"
    for k in ("1:parent:phone", "1:student"):
        assert "Reminder 1/6" in r[k]["body"] and "https://alcovia.example/app.apk" in r[k]["body"] and "Riya" in r[k]["body"]
    assert "Hi Riya" in r["1:student"]["body"] and "Parent1" not in r["1:student"]["body"]
    assert student(sid)["install_reminders_sent"] == 1 and job(sid, 2)["status"] == "pending"
    drain(); drain()
    assert len(inst(sid)) == 4


def test_no_student_number_means_no_student_message_and_no_error(client):
    sid = enroll(client, student_phone="")
    set_now(ist(14, 1)); drain(); drain()
    assert set(inst(sid)) == {"1:parent:phone", "1:parent:email", "1:cro"}
    assert job(sid, 1)["status"] == "done" and job(sid, 1)["last_error"] is None


def test_apk_url_setting_is_used_at_send_time(client):
    sid = enroll(client)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"apk_url": "https://cdn.test/v9.apk"}})
    set_now(ist(14, 1)); drain(); drain()
    assert "https://cdn.test/v9.apk" in inst(sid)["1:parent:phone"]["body"]


def test_reminder_falling_in_quiet_hours_is_pushed_to_8am(client):
    sid = enroll(client, at=ist(18))                                    # +4h = 22:00 IST
    assert timeutil.to_ist(job(sid, 1)["run_at"]).replace(second=0, microsecond=0) == ist(8, 0, day=15)
    set_now(ist(23)); drain()
    set_now(datetime(2026, 12, 15, 7, 59, tzinfo=IST)); drain()
    assert inst(sid) == {}
    set_now(datetime(2026, 12, 15, 8, 1, tzinfo=IST)); drain(); drain()
    assert len(inst(sid, 1)) == 4


def test_next_reminder_is_scheduled_from_the_actual_send_time(client):
    sid = enroll(client)
    set_now(ist(15, 30)); drain(); drain()                              # worker late: due 14:00, ran 15:30
    assert job(sid, 2)["run_at"] - student(sid)["last_install_reminder_at"] == timedelta(hours=4)


# ---------- stopping ----------
def test_first_login_between_scheduling_and_run_ends_the_job_without_sending(client):
    sid = enroll(client)
    assert login(client, sid).status_code == 200
    set_now(ist(14, 5)); drain(); drain()
    assert inst(sid) == {} and job(sid, 1)["status"] == "done" and job(sid, 2) is None and student(sid).get("install_reminders_sent", 0) == 0


def test_first_login_after_some_reminders_stops_the_rest(client):
    sid = enroll(client)
    set_now(ist(14, 1)); drain(); drain()
    assert len(inst(sid, 1)) == 4
    login(client, sid)
    set_now(ist(19)); drain(); drain()
    assert len(inst(sid)) == 4 and job(sid, 2)["status"] == "done" and job(sid, 3) is None


def test_after_max_reminders_exactly_one_install_escalation_and_no_more_reminders(client):
    sid = enroll(client)
    run_all(sid)
    assert student(sid)["install_reminders_sent"] == 6
    assert len(inst(sid)) == 24 and job(sid, 7) is None
    esc = list(db.get_db().notifications.find({"idempotency_key": {"$regex": f"^escalation:{sid}:"}}))
    assert [e["idempotency_key"] for e in esc] == [f"escalation:{sid}:install"] and esc[0]["recipient_role"] == "cro"
    assert "has not logged in to the app after 6 reminders" in esc[0]["body"] and "Riya" in esc[0]["body"] and "since the app link was sent" in esc[0]["body"]
    assert [(i["problem"], i["kind"]) for i in attention_items(sid)] == [("parent_unresponsive", "install")]
    set_now(timeutil.now() + timedelta(days=9)); drain(); drain()
    assert len(inst(sid)) == 24 and db.get_db().notifications.count_documents({"idempotency_key": {"$regex": f"^escalation:{sid}:"}}) == 1


def test_install_attention_clears_when_the_student_finally_logs_in(client):
    sid = enroll(client)
    run_all(sid)
    assert student_needs_attention(sid)
    assert login(client, sid).status_code == 200
    assert not student_needs_attention(sid) and attention_items(sid) == []
    assert "install" in student(sid)["escalations"]


def test_paused_student_gets_nothing_and_resume_helper_rearms(client):
    sid = enroll(client)
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": True}})
    set_now(ist(14, 5)); drain(); drain()
    assert inst(sid) == {} and job(sid, 1)["status"] == "done" and job(sid, 2) is None and student(sid)["install_reminder_skipped_n"] == 1
    db.get_db().students.update_one({"_id": sid}, {"$set": {"paused": False}})
    assert IR.schedule_next_install_reminder(sid) is not None and job(sid, 1)["status"] == "pending" and "install_reminder_skipped_n" not in student(sid)
    set_now(ist(19)); drain(); drain()
    assert len(inst(sid, 1)) == 4


def test_schedule_helper_returns_none_after_login_or_escalation(client):
    sid = enroll(client)
    db.get_db().students.update_one({"_id": sid}, {"$set": {"first_app_login_at": timeutil.now()}})
    assert IR.schedule_next_install_reminder(sid) is None


def test_once_escalated_no_more_install_reminders_even_if_max_is_raised(client):
    sid = enroll(client)
    run_all(sid)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 10}})
    assert IR.schedule_next_install_reminder(sid) is None and IR.run_install_reminder(sid, 7) == "escalated"


# ---------- idempotency / crash ----------
def test_rerunning_the_same_reminder_does_not_resend_or_double_count(client):
    sid = enroll(client)
    set_now(ist(14, 5)); drain(); drain()
    rows = db.get_db().notifications.count_documents({})
    attempts = sum(len(r["attempt_log"]) for r in db.get_db().notifications.find())
    IR.run_install_reminder(sid, 1); IR.run_install_reminder(sid, 1)
    db.get_db().jobs.update_one({"dedupe_key": f"install_reminder:{sid}:1"}, {"$set": {"status": "pending", "run_at": timeutil.now()}})
    drain(); drain()
    assert student(sid)["install_reminders_sent"] == 1 and db.get_db().notifications.count_documents({}) == rows
    assert sum(len(r["attempt_log"]) for r in db.get_db().notifications.find()) == attempts


def test_crash_after_sending_before_counting_then_restart_sends_once(client, monkeypatch):
    sid = enroll(client)
    set_now(ist(14, 5))
    real = R._send
    def send_then_crash(*a, **k):
        real(*a, **k)
        raise Crash()
    monkeypatch.setattr(R, "_send", send_then_crash)
    with pytest.raises(Crash):
        worker.tick(worker_id="w1")
    assert student(sid).get("install_reminders_sent", 0) == 0 and len(inst(sid)) == 4
    monkeypatch.setattr(R, "_send", real)
    db.get_db().jobs.update_one({"dedupe_key": f"install_reminder:{sid}:1"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    drain(); drain()
    assert student(sid)["install_reminders_sent"] == 1 and len(inst(sid)) == 4 and sum(len(r["attempt_log"]) for r in inst(sid).values()) == 4
    assert job(sid, 2)["status"] == "pending"


def test_out_of_order_install_reminder_is_not_sent(client):
    sid = enroll(client)
    assert IR.run_install_reminder(sid, 2) == "out_of_order" and inst(sid) == {}


def test_hook_in_send_app_link_is_idempotent(client):
    from app.services.app_link import send_app_link
    sid = enroll(client)
    send_app_link(sid); send_app_link(sid)
    assert db.get_db().jobs.count_documents({"type": "install_reminder"}) == 1


def test_settings_are_shared_with_form_reminders_and_changes_apply_to_later_ones(client):
    sid = enroll(client)
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"reminder_interval_hours": 1, "max_reminders": 2}})
    first_run = job(sid, 1)["run_at"]
    set_now(ist(14, 5)); drain(); drain()
    assert first_run == job(sid, 1)["run_at"] and job(sid, 2)["run_at"] - student(sid)["last_install_reminder_at"] == timedelta(hours=1)
    run_all(sid)
    assert student(sid)["install_reminders_sent"] == 2 and "install" in student(sid)["escalations"]


def test_no_cross_student_leakage_in_install_reminders(client):
    a = enroll(client, 1, "Alice", student_phone="+919822223456")
    b = enroll(client, 2, "Bobby", at=ist(10, 5), student_phone="+919833334567")
    set_now(ist(14, 30)); drain(); drain()
    for sid, mine, theirs, other_phone in ((a, "Alice", "Bobby", "+919833334567"), (b, "Bobby", "Alice", "+919822223456")):
        assert len(inst(sid)) == 4
        for r in inst(sid).values():
            assert mine in r["body"] and theirs not in r["body"] and other_phone not in r["body"]


def test_unknown_student_raises(client):
    from bson import ObjectId
    with pytest.raises(LookupError):
        IR.run_install_reminder(ObjectId(), 1)
    with pytest.raises(LookupError):
        IR.schedule_next_install_reminder(ObjectId())


# ---------- the whole flow ----------
def test_end_to_end_payment_link_form_apk_install_reminders_then_first_login_stops(client):
    set_now(ist(10))
    assert client.post("/admin/dev/simulate-payment", headers={"X-Admin-Password": "pw"}, json={"student_phone": "+919822223456"}).status_code == 200
    drain()
    sid = db.get_db().students.find_one()["_id"]
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.post(url, data={"parent_name": "Demo Parent", "student_name": "Demo Student", "student_phone": "+919822223456"}).status_code == 200
    drain()
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": f"^app-link:{sid}"}}) == 3
    assert db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"})["status"] == "pending"      # form reminder still queued...
    set_now(ist(14, 30)); drain(); drain()
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^form-reminder"}}) == 0   # ...but silent: form is done
    assert len(inst(sid, 1)) == 4                                                                              # install reminder 1 went out
    set_now(ist(19, 0)); drain(); drain()
    assert len(inst(sid, 2)) == 4
    assert login(client, sid).json() == {"first_login": True, "onboarding_required": True}
    before = db.get_db().notifications.count_documents({})
    set_now(ist(12, 0, day=15)); drain(); drain()
    set_now(ist(12, 0, day=16)); drain(); drain()
    assert db.get_db().notifications.count_documents({}) == before and len(inst(sid)) == 8
    assert db.get_db().jobs.count_documents({"type": "install_reminder", "status": "pending"}) == 0
    assert not student_needs_attention(sid)


def test_form_kind_behaviour_is_unchanged_keys_and_fields(client):
    set_now(ist(10))
    sid = enroll_student("trial", "trial:keep", {"name": "P", "phone": "+919811112345", "email": "m@example.com"}, {"name": "Riya", "phone": ""}).student["_id"]
    drain()
    assert db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"}) is not None
    set_now(ist(14, 1)); drain(); drain()
    keys = {r["idempotency_key"] for r in db.get_db().notifications.find({"idempotency_key": {"$regex": "^form-reminder"}})}
    assert keys == {f"form-reminder:{sid}:1:parent:phone", f"form-reminder:{sid}:1:parent:email", f"form-reminder:{sid}:1:cro"}
    s = student(sid)
    assert s["form_reminders_sent"] == 1 and "last_form_reminder_at" in s and "install_reminders_sent" not in s
