import re
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import onboarding_form as F
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.services.links import issue_link, resolve_link
from app.workers import worker

GOOD = {"parent_name": "Meera Shah", "student_name": "Riya Shah", "student_phone": "98222 23456", "preferred_language": "hi"}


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


def enroll(n=1, name="Riya", send=False, **kw):
    sid = enroll_student("trial", f"trial:of{n}", {"name": f"Parent{n}", "phone": kw.get("phone", "+919811112345"), "email": "m@example.com"}, {"name": name, "phone": ""}).student["_id"]
    if send:
        drain()
    return sid


def path(sid):
    return "/onboard/" + issue_link(sid).token


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def jobs():
    return list(db.get_db().jobs.find({"type": "send_app_link"}))


def post(client, p, data=GOOD):
    return client.post(p, data=data)


# ---------- criteria ----------
def test_get_renders_the_form_prefilled_with_only_this_students_data(client):
    a, b = enroll(1, "Alice"), enroll(2, "Bobby")
    r = client.get(path(a))
    assert r.status_code == 200 and "<form" in r.text and 'name="student_name"' in r.text and 'value="Alice"' in r.text
    assert "Bobby" not in r.text and "Parent2" not in r.text and "m@example.com" not in r.text and "+9198" not in r.text
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer" and r.headers["x-robots-tag"] == "noindex"
    assert "action=" not in r.text                                    # posts to the same URL: the token is never embedded in the page


def test_submit_sets_form_completed_saves_values_and_queues_exactly_one_job(client):
    sid = enroll()
    p = path(sid)
    r = post(client, p)
    assert r.status_code == 200 and "Thank you" in r.text and "Riya Shah" in r.text
    s = student(sid)
    assert s["form_completed_at"] is not None and s["student_name"] == "Riya Shah" and s["parent_name"] == "Meera Shah"
    assert s["student_phone"] == "9822223456" and s["preferred_language"] == "hi"           # normalised exactly like the trial form
    j = jobs()
    assert len(j) == 1 and j[0]["dedupe_key"] == f"send_app_link:{sid}" and j[0]["status"] == "pending" and j[0]["payload"] == {"student_id": str(sid)}
    assert j[0]["run_at"] <= timeutil.now() and j[0]["run_at"] > timeutil.now() - timedelta(seconds=30)      # immediately, not polled later
    assert resolve_link(p.rsplit("/", 1)[1]).status == "used"
    assert r.headers["cache-control"] == "no-store"


def test_submit_queue_is_picked_up_by_the_app_link_handler(client):
    sid = enroll()
    post(client, path(sid))
    drain()
    assert jobs()[0]["status"] == "done" and student(sid)["app_link_sent_at"] is not None


def test_second_submit_refresh_and_double_click_keep_first_values_and_one_job(client):
    sid = enroll()
    p = path(sid)
    post(client, p)
    first = student(sid)
    r = post(client, p, {**GOOD, "student_name": "Changed", "student_phone": "9000000000"})
    assert r.status_code == 200 and "Thank you" in r.text and "Changed" not in r.text and "Riya Shah" in r.text
    assert client.get(p).status_code == 200 and "Thank you" in client.get(p).text and "<form" not in client.get(p).text
    s = student(sid)
    assert s["student_name"] == "Riya Shah" and s["form_completed_at"] == first["form_completed_at"] and s["student_phone"] == "9822223456"
    assert len(jobs()) == 1


def test_ten_concurrent_submits_one_winner_one_job_first_values(client):
    sid = enroll()
    p = path(sid)
    out = []
    def go(i):
        out.append(client.post(p, data={**GOOD, "student_name": f"Name{i}"}))
    ts = [threading.Thread(target=go, args=(i,)) for i in range(10)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert all(r.status_code == 200 and "Thank you" in r.text for r in out)
    assert len(jobs()) == 1
    s = student(sid)
    assert re.fullmatch(r"Name\d", s["student_name"]) and s["form_completed_at"] is not None
    assert db.get_db().onboarding_links.count_documents({"used_at": None}) == 0


def test_only_one_winner_in_the_guarded_update(client):
    sid = enroll()
    res = resolve_link(path(sid).rsplit("/", 1)[1])
    results = []
    ts = [threading.Thread(target=lambda: results.append(F.submit_form(res, {"student_name": "X", "parent_name": "P", "student_phone": None, "preferred_language": None})[0])) for _ in range(10)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert results.count(True) == 1 and len(jobs()) == 1


# ---------- validation ----------
def test_invalid_phone_inline_error_400_nothing_saved_token_not_consumed(client):
    sid = enroll()
    p = path(sid)
    r = post(client, p, {**GOOD, "student_phone": "12ab"})
    assert r.status_code == 400 and "Phone looks invalid" in r.text and "<form" in r.text and 'value="12ab"' in r.text
    s = student(sid)
    assert s.get("form_completed_at") is None and s["student_name"] == "Riya" and jobs() == []
    assert resolve_link(p.rsplit("/", 1)[1]).status == "valid"
    assert post(client, p).status_code == 200 and len(jobs()) == 1             # fixing and resubmitting works


@pytest.mark.parametrize("bad, field", [
    ({"student_name": ""}, "student_name"), ({"student_name": "   "}, "student_name"), ({"parent_name": ""}, "parent_name"),
    ({"student_name": "x" * 101}, "student_name"), ({"parent_name": "y" * 101}, "parent_name"), ({"student_name": "a\x00b"}, "student_name"),
    ({"student_phone": "1" * 40}, "student_phone"), ({"student_phone": "123"}, "student_phone"), ({"student_phone": "+1234567890123456"}, "student_phone"),
    ({"preferred_language": "klingon"}, "preferred_language"), ({"preferred_language": "x" * 5000}, "preferred_language"),
])
def test_field_validation_and_length_limits(client, bad, field):
    sid = enroll()
    p = path(sid)
    r = post(client, p, {**GOOD, **bad})
    assert r.status_code == 400 and 'role="alert"' in r.text
    assert student(sid).get("form_completed_at") is None and jobs() == [] and resolve_link(p.rsplit("/", 1)[1]).status == "valid"


def test_maximum_length_values_are_accepted(client):
    sid = enroll()
    r = post(client, path(sid), {**GOOD, "student_name": "s" * 100, "parent_name": "p" * 100})
    assert r.status_code == 200 and student(sid)["student_name"] == "s" * 100


def test_oversized_body_rejected_without_saving(client):
    sid = enroll()
    p = path(sid)
    r = client.post(p, data={**GOOD, "student_name": "z" * 50_000})
    assert r.status_code == 400 and student(sid).get("form_completed_at") is None and jobs() == []
    assert resolve_link(p.rsplit("/", 1)[1]).status == "valid"


def test_empty_post_body_is_a_validation_error(client):
    sid = enroll()
    r = client.post(path(sid), content=b"")
    assert r.status_code == 400 and student(sid).get("form_completed_at") is None


def test_optional_fields_blank(client):
    sid = enroll()
    r = post(client, path(sid), {"parent_name": "Meera", "student_name": "Riya", "student_phone": "", "preferred_language": ""})
    s = student(sid)
    assert r.status_code == 200 and s["student_phone"] is None and s["preferred_language"] is None and s["form_completed_at"] is not None
    assert post(client, path(enroll(2)), {"parent_name": "M", "student_name": "R"}).status_code == 200      # fields absent entirely


def test_values_are_html_escaped(client):
    sid = enroll()
    p = path(sid)
    r = post(client, p, {**GOOD, "student_name": "<script>alert(1)</script>", "student_phone": "bad"})
    assert "<script>alert" not in r.text and "&lt;script&gt;" in r.text
    r = post(client, p, {**GOOD, "student_name": "<b>x</b>"})
    assert "<b>x</b>" not in r.text and "&lt;b&gt;" in r.text


# ---------- tokens ----------
def test_unknown_expired_and_replaced_tokens_get_identical_404_for_get_and_post(client):
    sid = enroll()
    old = path(sid)
    new = path(sid)                                                          # resend invalidates `old`
    expired = path(enroll(2))
    db.get_db().onboarding_links.update_one({"student_id": enroll(2)}, {"$set": {"expires_at": timeutil.now() - timedelta(hours=1)}})
    cases = [old, "/onboard/" + "A" * 43, "/onboard/x", "/onboard/%20", "/onboard/", "/onboard"]
    bodies = set()
    for c in cases:
        for method in (client.get, client.post):
            r = method(c) if method == client.get else client.post(c, data=GOOD)
            assert r.status_code == 404 and r.headers["cache-control"] == "no-store"
            bodies.add(r.text)
    assert len(bodies) == 1
    assert student(sid).get("form_completed_at") is None and jobs() == []
    assert client.post(new, data=GOOD).status_code == 200


def test_expired_token_post_is_rejected_and_saves_nothing(client):
    sid = enroll()
    p = path(sid)
    db.get_db().onboarding_links.update_one({"student_id": sid}, {"$set": {"expires_at": timeutil.now() - timedelta(seconds=1)}})
    assert post(client, p).status_code == 404 and student(sid).get("form_completed_at") is None and jobs() == []


def test_link_expiring_via_the_clock_blocks_the_submit(client):
    sid = enroll()
    p = path(sid)
    assert client.get(p).status_code == 200
    timeutil.advance(hours=73)
    assert post(client, p).status_code == 404 and student(sid).get("form_completed_at") is None


def test_one_student_cannot_submit_for_another(client):
    a, b = enroll(1, "Alice"), enroll(2, "Bobby")
    pa = path(a)
    post(client, pa, {**GOOD, "student_name": "Alice A"})
    assert student(a)["student_name"] == "Alice A" and student(b)["student_name"] == "Bobby" and student(b).get("form_completed_at") is None
    assert [j["dedupe_key"] for j in jobs()] == [f"send_app_link:{a}"]


def test_extra_posted_fields_are_ignored(client):
    sid = enroll()
    post(client, path(sid), {**GOOD, "parent_phone": "+910000000000", "cro_id": "hacked", "form_completed_at": "x", "_id": "1", "paused": "1"})
    s = student(sid)
    assert s["parent_phone"] == "+919811112345" and s["cro_id"] != "hacked" and s.get("paused") is None


# ---------- crash repair ----------
def test_crash_after_form_saved_before_job_queued_is_repaired_by_refresh(client, monkeypatch):
    sid = enroll()
    p = path(sid)
    def boom(*a, **k):
        raise RuntimeError("crash")
    monkeypatch.setattr(F, "ensure_app_link_job", boom)
    with pytest.raises(RuntimeError, match="crash"):
        client.post(p, data=GOOD)
    assert student(sid)["form_completed_at"] is not None and jobs() == []
    monkeypatch.undo()
    assert client.get(p).status_code == 200                                  # the page itself repairs it
    assert len(jobs()) == 1 and resolve_link(p.rsplit("/", 1)[1]).status == "used"


def test_crash_repair_via_resubmit_when_link_was_not_marked_used(client, monkeypatch):
    sid = enroll()
    p = path(sid)
    monkeypatch.setattr(F, "mark_used", lambda *_: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        client.post(p, data=GOOD)
    assert student(sid)["form_completed_at"] is not None and resolve_link(p.rsplit("/", 1)[1]).status == "valid"
    monkeypatch.undo()
    r = post(client, p, {**GOOD, "student_name": "Other"})
    assert r.status_code == 200 and "Thank you" in r.text and student(sid)["student_name"] == "Riya Shah"
    assert len(jobs()) == 1 and resolve_link(p.rsplit("/", 1)[1]).status == "used"


def test_completed_via_another_link_shows_thank_you_and_consumes_this_one(client):
    sid = enroll()
    p1, p2 = path(sid), None
    post(client, p1)
    db.get_db().onboarding_links.update_one({"student_id": sid}, {"$set": {"invalidated_at": None}})   # pretend an older link survived
    link = issue_link(sid)
    db.get_db().onboarding_links.update_many({"student_id": sid}, {"$set": {"invalidated_at": None}})
    r = client.get("/onboard/" + link.token)
    assert "Thank you" in r.text and "<form" not in r.text and len(jobs()) == 1


# ---------- reminders stop ----------
def test_pending_form_reminder_stops_after_submit_end_to_end(client):
    set_now(datetime(2026, 12, 14, 10, 0, tzinfo=IST))
    sid = enroll(send=True)
    j = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"})
    assert j["status"] == "pending"
    p = OL.latest_sent_url(sid)
    r = client.post(p.replace("https://app.alcovia.test", ""), data=GOOD)
    assert r.status_code == 200 and student(sid)["form_completed_at"] is not None
    drain()                                                           # the APK messages (task 16) go out now
    NOT_INSTALL = {"idempotency_key": {"$not": {"$regex": "^install-reminder"}}}   # install reminders (task 18) legitimately start now
    before = db.get_db().notifications.count_documents(NOT_INSTALL)
    set_now(datetime(2026, 12, 14, 14, 30, tzinfo=IST))
    drain()
    after = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:1"})
    assert after["status"] == "done" and db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^form-reminder"}}) == 0
    assert db.get_db().notifications.count_documents(NOT_INSTALL) == before and db.get_db().jobs.count_documents({"dedupe_key": f"form_reminder:{sid}:2"}) == 0
    set_now(datetime(2026, 12, 15, 12, 0, tzinfo=IST)); drain()
    assert db.get_db().notifications.count_documents({"idempotency_key": {"$regex": "^form-reminder"}}) == 0


def test_stage_is_not_stored_as_a_column(client):
    sid = enroll()
    post(client, path(sid))
    assert not any(k in student(sid) for k in ("stage", "status", "onboarding_stage"))


def test_token_never_in_access_log_for_post_too():
    import logging
    from app.main import RedactOnboardTokens
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "POST", "/onboard/SECRETSECRETSECRETSECRETSECRETSECRET123", "1.1", 200), None)
    RedactOnboardTokens().filter(rec)
    assert "SECRET" not in rec.getMessage() and "POST /onboard/[redacted]" in rec.getMessage()
