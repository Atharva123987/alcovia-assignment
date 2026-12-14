import threading
from datetime import timedelta

import pytest
from bson import ObjectId

from app import db as appdb
from app.core import timeutil
from app.services import notify as N
from app.services import providers
from app.services.notify import attention_items, notify, student_needs_attention
from app.services.templates import UnknownTemplate, render
from app.workers import worker


class Crash(BaseException):
    """Simulates the process being killed (not caught by the worker's `except Exception`)."""


@pytest.fixture()
def student(database):
    def make(**over):
        doc = {"student_name": "Riya", "parent_name": "Meera", "parent_phone": "+919811112345", "parent_email": "meera@example.com",
               "student_phone": "+919822223456", "cro_id": "cro_1", **over}
        return database.students.insert_one(doc).inserted_id
    return make


def row(database, key="k"):
    return database.notifications.find_one({"idempotency_key": key})


def go(student_id, key="k", **kw):
    return notify(student_id, kw.pop("recipient", "parent"), "test", kw.pop("template_key", "nudge_student"), key, **kw)


def expire_lease(database):
    database.jobs.update_one({}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})


# ---------- happy path / idempotency ----------
def test_notify_renders_template_and_delivers_via_first_channel(database, student):
    sid = student()
    r = go(sid, template_key="apk_parent", variables={"apk_url": "https://a.test/x.apk", "login_code": "ABC"})
    assert r["status"] == "queued" and database.notifications.count_documents({}) == 1
    assert worker.tick() == 1
    r = row(database)
    assert r["status"] == "delivered" and r["channel_used"] == "sms" and r["attempts"] == 1
    assert r["body"] == "Thanks Meera! Install the Alcovia app for Riya: https://a.test/x.apk . Login code: ABC"
    assert [(e["channel"], e["status"]) for e in r["attempt_log"]] == [("sms", "delivered")]


def test_duplicate_calls_send_once(database, student):
    sid = student()
    for _ in range(3):
        go(sid)
    worker.tick()
    go(sid); worker.tick()                                  # even after delivery
    assert database.notifications.count_documents({}) == 1 and database.jobs.count_documents({}) == 1
    assert row(database)["attempts"] == 1 and len(row(database)["attempt_log"]) == 1


def test_concurrent_duplicate_calls_and_two_workers_send_once(database, student):
    sid = student()
    ts = [threading.Thread(target=go, args=(sid,)) for _ in range(10)]
    [t.start() for t in ts]; [t.join() for t in ts]
    ws = [threading.Thread(target=worker.tick, args=(f"w{i}",)) for i in range(2)]
    [t.start() for t in ws]; [t.join() for t in ws]
    assert database.notifications.count_documents({}) == 1
    assert row(database)["attempts"] == 1 and row(database)["status"] == "delivered"


def test_different_keys_are_independent_notifications(database, student):
    sid = student()
    go(sid, "a"); go(sid, "b"); worker.tick()
    assert database.notifications.count_documents({"status": "delivered"}) == 2


# ---------- retry ----------
def test_transient_failure_then_success_is_two_attempts_with_backoff(database, student):
    sid = student(parent_phone="+919811119999")              # 9999: transient on first attempt
    go(sid)
    worker.tick()
    r = row(database)
    assert r["status"] == "retrying" and r["attempts"] == 1
    assert abs((r["next_attempt_at"] - timeutil.now()).total_seconds() - 30) < 3
    assert worker.tick() == 0                                # not before backoff elapsed
    timeutil.advance(minutes=1)
    worker.tick()
    r = row(database)
    assert r["status"] == "delivered" and r["attempts"] == 2 and r["channel_used"] == "sms"
    assert [(e["channel"], e["status"], e["kind"]) for e in r["attempt_log"]] == [("sms", "failed", "transient"), ("sms", "delivered", None)]
    assert database.jobs.find_one({})["status"] == "done"


def test_retries_exhaust_after_3_tries_then_fall_back_to_next_channel(database, student, monkeypatch):
    class AlwaysTransient:
        def deliver(self, to, attempt):
            return providers.Outcome(False, "transient", "gateway_down")
    monkeypatch.setitem(providers.PROVIDERS, "sms", AlwaysTransient())
    sid = student()
    go(sid)
    worker.tick()
    waits = []
    for _ in range(2):
        waits.append(round((row(database)["next_attempt_at"] - timeutil.now()).total_seconds()))
        timeutil.advance(minutes=3); worker.tick()
    assert waits == [30, 60]                                  # exponential backoff
    r = row(database)
    assert [e["channel"] for e in r["attempt_log"]] == ["sms", "sms", "sms", "whatsapp"]
    assert r["status"] == "delivered" and r["channel_used"] == "whatsapp"


# ---------- fallback ----------
def test_invalid_phone_falls_back_to_email_and_is_flagged(database, student):
    sid = student(parent_phone="+919811110000")              # 0000: invalid number
    go(sid)
    worker.tick()
    r = row(database)
    assert r["status"] == "delivered" and r["channel_used"] == "email"
    assert [(e["channel"], e["reason"]) for e in r["attempt_log"]] == [("sms", "invalid_number"), ("whatsapp", "invalid_number"), ("email", None)]
    assert student_needs_attention(sid) is True
    [item] = attention_items(sid)
    assert item["problem"] == "contact_problem" and item["reasons"] == ["invalid_number"]


def test_all_channels_failing_marks_failed_and_flags_student(database, student):
    sid = student(parent_phone="+919811110000", parent_email="x@bounce.test")
    go(sid)
    worker.tick()
    r = row(database)
    assert r["status"] == "failed" and r["failure_reason"] == "email_bounced" and r["attempts"] == 3
    assert [e["status"] for e in r["attempt_log"]] == ["failed", "failed", "bounced"]
    assert student_needs_attention(sid) and attention_items(sid)[0]["problem"] == "delivery_failed"
    assert database.jobs.find_one({})["status"] == "done"     # a failed delivery is a recorded outcome, not a crashed job
    worker.tick(); assert row(database)["attempts"] == 3      # terminal: nothing more is sent


def test_missing_contact_details_fall_through_and_fail_visibly(database, student):
    sid = student(parent_phone=None, parent_email=None)
    go(sid)
    worker.tick()
    r = row(database)
    assert r["status"] == "failed" and r["failure_reason"] == "missing_recipient" and len(r["attempt_log"]) == 3


def test_healthy_student_is_not_flagged(database, student):
    sid = student(); go(sid); worker.tick()
    assert not student_needs_attention(sid) and attention_items() == []


def test_cro_chain_falls_back_to_email(database, student):
    database.cros.update_one({"code": "cro_1"}, {"$set": {"phone": "+919800000000"}})   # ends 0000 -> invalid
    sid = student()
    go(sid, recipient="cro", template_key="link_cro")
    worker.tick()
    r = row(database)
    assert [e["channel"] for e in r["attempt_log"]] == ["sms", "email"] and r["channel_used"] == "email"
    assert r["recipient_role"] == "cro" and r["attempt_log"][-1]["recipient"] == "asha@alcovia.example"


def test_explicit_channel_chain_is_respected(database, student):
    sid = student(); go(sid, channels=["email"]); worker.tick()
    assert [e["channel"] for e in row(database)["attempt_log"]] == ["email"]


# ---------- crash safety ----------
def _crash_once(monkeypatch, obj, name):
    real, calls = getattr(obj, name), {"n": 0}

    def wrapper(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash()
        return real(*a, **k)
    monkeypatch.setattr(obj, name, wrapper)


def test_crash_after_provider_success_before_db_update_does_not_resend(database, student, monkeypatch):
    sid = student(); go(sid)
    _crash_once(monkeypatch, N, "_apply")                     # process "killed" right after the provider succeeded
    with pytest.raises(Crash):
        worker.tick()
    r = row(database)
    assert r["status"] == "sending" and len(r["attempt_log"]) == 1 and r["attempt_log"][0]["status"] == "delivered"
    expire_lease(database)
    assert worker.tick() == 1                                 # restart picks the job up again
    r = row(database)
    assert r["status"] == "delivered" and r["attempts"] == 1 and len(r["attempt_log"]) == 1   # NOT sent a second time
    assert database.jobs.find_one({})["status"] == "done"


def test_crash_after_sending_marked_but_before_provider_call_sends_exactly_once(database, student, monkeypatch):
    sid = student(); go(sid)
    _crash_once(monkeypatch, providers, "send")               # died before the provider did anything
    with pytest.raises(Crash):
        worker.tick()
    assert row(database)["status"] == "sending" and row(database)["attempt_log"] == []
    expire_lease(database)
    worker.tick()
    r = row(database)
    assert r["status"] == "delivered" and r["attempts"] == 1 and len(r["attempt_log"]) == 1


def test_crash_between_failed_attempt_and_fallback_resumes_without_resending(database, student, monkeypatch):
    sid = student(parent_phone="+919811110000"); go(sid)
    _crash_once(monkeypatch, N, "_apply")
    with pytest.raises(Crash):
        worker.tick()
    expire_lease(database)
    worker.tick()
    r = row(database)
    assert [e["channel"] for e in r["attempt_log"]] == ["sms", "whatsapp", "email"]   # sms attempted once, not twice
    assert r["status"] == "delivered"


def test_handler_error_is_retried_by_queue_and_still_sends_once(database, student, monkeypatch):
    sid = student(); go(sid)
    real, calls = N._apply, {"n": 0}

    def flaky_apply(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return real(*a, **k)
    monkeypatch.setattr(N, "_apply", flaky_apply)
    worker.tick()
    assert database.jobs.find_one({})["status"] == "pending" and "db blip" in database.jobs.find_one({})["last_error"]
    timeutil.advance(minutes=2); worker.tick()
    assert row(database)["attempts"] == 1 and row(database)["status"] == "delivered"


# ---------- validation ----------
def test_bad_inputs_raise_clear_errors_and_create_nothing(database, student):
    sid = student()
    with pytest.raises(LookupError):
        go(ObjectId())
    with pytest.raises(providers.UnknownChannel):
        go(sid, channels=["telegram"])
    with pytest.raises(ValueError):
        go(sid, channels=[])
    with pytest.raises(ValueError):
        go(sid, recipient="alien")
    with pytest.raises(UnknownTemplate):
        go(sid, template_key="nope")
    assert database.notifications.count_documents({}) == 0 and database.jobs.count_documents({}) == 0


def test_timestamps_use_the_fast_forward_clock(database, student):
    timeutil.advance(hours=5)
    sid = student(); go(sid); worker.tick()
    r = row(database)
    for ts in (r["created_at"], r["attempt_log"][0]["at"]):
        assert timedelta(hours=5) - timedelta(seconds=3) < ts - timeutil.real_now() < timedelta(hours=5, seconds=3)


# ---------- queue reschedule ----------
def test_handler_returning_a_datetime_reschedules_without_counting_as_failure(database):
    from app.workers import queue
    from app.workers.registry import HANDLERS, register
    runs = []

    @register("again")
    def _h(job):
        runs.append(1)
        return timeutil.now() + timedelta(minutes=5) if len(runs) < 3 else None
    try:
        queue.enqueue("again", "ag")
        for _ in range(3):
            worker.tick(); timeutil.advance(minutes=6)
        j = database.jobs.find_one({"dedupe_key": "ag"})
        assert len(runs) == 3 and j["status"] == "done" and j["attempts"] == 1
    finally:
        HANDLERS.pop("again", None)


# ---------- templates ----------
def test_templates_seeded_and_db_edit_wins_and_missing_var_is_blank(database):
    assert database.templates.count_documents({}) >= 13
    assert render("nudge_student", {"student_name": "Riya"}).startswith("Hi Riya,")
    database.templates.update_one({"key": "nudge_student"}, {"$set": {"body": "Yo {{student_name}} {{ nothing }}!"}})
    assert render("nudge_student", {"student_name": "Riya"}) == "Yo Riya !"
    with pytest.raises(UnknownTemplate):
        render("nope", {})


def test_template_edits_survive_restart_reseed(test_uri):
    d = appdb.init_db(test_uri)
    d.templates.update_one({"key": "link"}, {"$set": {"body": "custom"}}); appdb.close()
    d = appdb.init_db(test_uri)
    assert d.templates.find_one({"key": "link"})["body"] == "custom" and d.templates.count_documents({"key": "link"}) == 1
    appdb.close()
