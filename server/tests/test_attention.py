import time
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.collection import Collection

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import attention as A
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.services.escalation import escalate
from app.services.notify import attention_items, notify, student_needs_attention
from app.workers import worker

HA = {"X-Admin-Password": "pw"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"})
        yield c


def set_now(dt):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": int((dt - timeutil.real_now()).total_seconds() * 1000)}})


def ist(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def enroll(n=1, name="Riya", phone="+919811112345", email="m@example.com"):
    return enroll_student("trial", f"trial:a{n}", {"name": f"Parent{n}", "phone": phone, "email": email}, {"name": name, "phone": ""}).student["_id"]


def att(client, **p):
    r = client.get("/admin/api/attention", params=p, headers=HA)
    assert r.status_code == 200
    return r.json()


def rows_for(client, sid, **p):
    return [r for r in att(client, **p)["items"] if r["student_id"] == str(sid)]


def run_reminders(sid, n=12):
    for _ in range(n):
        j = db.get_db().jobs.find_one({"type": "form_reminder", "status": "pending"}, sort=[("run_at", 1)])
        if j is None:
            return
        set_now(max(j["run_at"], timeutil.now()) + timedelta(minutes=1))
        drain(); drain()


# ---------- reasons from magic values ----------
def test_invalid_phone_shows_with_the_right_reason(client):
    sid = enroll(phone="+919811110000", email="")
    drain()
    r = rows_for(client, sid)
    assert r and {x["problem"] for x in r} == {"delivery_failed"} and "invalid phone number" in r[0]["detail"] and "+919811110000" in r[0]["detail"]
    assert r[0]["student_name"] == "Riya" and r[0]["at_ist"].endswith("IST") and r[0]["label"]


def test_bounced_email_shows_as_contact_problem_when_delivered_via_fallback(client):
    sid = enroll(phone="+919811112345", email="x@bounce.test")
    drain()
    notify(sid, "parent", "demo", "apk_parent", "demo:chain", channels=["email", "sms"])      # email bounces -> falls back to sms and delivers
    drain(); drain()
    r = [x for x in rows_for(client, sid) if x["problem"] == "contact_problem"]
    assert r and "email bounced" in r[0]["detail"] and "x@bounce.test" in r[0]["detail"]
    failed = [x for x in rows_for(client, sid) if x["problem"] == "delivery_failed"]
    assert any("email bounced" in x["detail"] for x in failed)                                  # the email-only link message failed outright


def test_escalated_student_appears_after_max_reminders(client):
    sid = enroll()
    drain()
    assert rows_for(client, sid) == []
    run_reminders(sid)
    assert db.get_db().students.find_one({"_id": sid})["form_reminders_sent"] == 6
    r = [x for x in rows_for(client, sid) if x["problem"] == "parent_unresponsive"]
    assert len(r) == 1 and "onboarding form" in r[0]["detail"] and r[0]["kind"] == "form" and r[0]["at_ist"]
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.post(url, data={"parent_name": "P", "student_name": "Riya"}).status_code == 200      # parent finally acts
    assert [x for x in rows_for(client, sid) if x["problem"] == "parent_unresponsive"] == []


def test_stuck_beyond_threshold_and_onboarded_or_fresh_excluded(client):
    now = timeutil.now()
    mk = lambda name, hours, **kw: db.get_db().students.insert_one({"student_name": name, "parent_name": "P", "created_at": now - timedelta(hours=hours), "link_sent_at": now - timedelta(hours=hours), **kw}).inserted_id
    old, fresh, done = mk("Old", 30), mk("Fresh", 2), mk("Done", 100, form_completed_at=now, app_link_sent_at=now, first_app_login_at=now, onboarding_completed_at=now)
    paused = mk("Paused", 50, paused=True)
    assert {x["student_name"] for x in att(client, reason="stuck")["items"]} == {"Old", "Paused"}
    assert any("(paused)" in x["detail"] for x in att(client, reason="stuck")["items"])
    assert "Link sent for 1d 6h" in [x["detail"] for x in rows_for(client, old)][0]
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"stuck_threshold_hours": 1}})          # configurable
    assert {x["student_name"] for x in att(client, reason="stuck")["items"]} == {"Old", "Paused", "Fresh"}


def test_failed_jobs_appear_and_finished_notify_jobs_do_not(client):
    sid = enroll()
    drain()
    db.get_db().jobs.insert_one({"type": "send_app_link", "dedupe_key": f"send_app_link:{sid}", "status": "failed", "run_at": timeutil.now(), "attempts": 5,
                                 "payload": {"student_id": str(sid)}, "last_error": "boom"})
    n = db.get_db().notifications.find_one({"student_id": sid})
    db.get_db().jobs.insert_one({"type": "notify", "dedupe_key": "notify:x", "status": "failed", "run_at": timeutil.now(), "attempts": 5, "payload": {"idempotency_key": n["idempotency_key"]}, "last_error": "late"})
    r = [x for x in rows_for(client, sid) if x["problem"] == "job_failed"]
    assert len(r) == 1 and "send_app_link failed after 5 attempts: boom" in r[0]["detail"]          # delivered notification's failed job is ignored


def test_student_with_several_problems_shows_each_reason(client):
    sid = enroll(phone="+919811110000", email="")
    drain()
    run_reminders(sid)
    set_now(timeutil.now() + timedelta(days=3))
    reasons = {x["problem"] for x in rows_for(client, sid)}
    assert {"delivery_failed", "parent_unresponsive", "stuck"} <= reasons
    d = att(client)
    assert d["students"] == 1 and d["total"] == sum(d["counts"].values())


# ---------- fixed problems disappear ----------
def test_problem_disappears_when_the_contact_is_corrected_or_a_later_send_succeeds(client):
    sid = enroll(phone="+919811110000", email="")
    drain()
    assert student_needs_attention(sid)
    db.get_db().students.update_one({"_id": sid}, {"$set": {"parent_phone": "+919811112345"}})          # admin corrects the number
    assert not student_needs_attention(sid) and attention_items(sid) == [] and rows_for(client, sid) == []
    db.get_db().students.update_one({"_id": sid}, {"$set": {"parent_phone": "+919811110000"}})
    assert student_needs_attention(sid)                                                                 # wrong again -> back
    n = db.get_db().notifications.find_one({"student_id": sid, "status": "failed"})
    db.get_db().notifications.insert_one({"idempotency_key": "later", "student_id": sid, "recipient_role": "parent", "status": "delivered", "attempts": 1, "created_at": timeutil.now(),
                                          "attempt_log": [{"attempt": 1, "channel": "sms", "recipient": "+919811110000", "status": "delivered", "kind": None, "reason": None, "at": timeutil.now() + timedelta(minutes=5)}]})
    assert not student_needs_attention(sid)                                                              # a later delivery to the same address fixed it


def test_unfixed_problem_stays_and_other_students_are_unaffected(client):
    bad, good = enroll(1, "Bad", phone="+919811110000", email=""), enroll(2, "Good")
    drain()
    db.get_db().students.update_one({"_id": good}, {"$set": {"parent_phone": "+919855555555"}})
    assert student_needs_attention(bad) and not student_needs_attention(good)
    assert {x["student_id"] for x in att(client)["items"]} == {str(bad)}


# ---------- page ----------
def test_page_content_filters_nav_and_empty_state(client):
    page = client.get("/admin/attention")
    assert page.status_code == 200 and "Nothing needs attention" in page.text and 'href="/admin/attention">Needs attention</a>' in page.text
    sid = enroll(phone="+919811110000", email="")
    drain()
    html = client.get("/admin/attention").text
    assert f'/admin/students/{sid}' in html and "delivery_failed" in html and "invalid phone number" in html and "Riya" in html
    assert "Nothing needs attention for this reason" in client.get("/admin/attention?reason=stuck").text
    assert "invalid phone number" in client.get("/admin/attention?reason=delivery_failed").text
    assert client.get("/admin/attention?reason=<script>&page=zz").status_code == 200


def test_autoescape_and_pagination(client):
    sid = enroll(name="<script>alert(1)</script>", phone="+919811110000", email="")
    drain()
    html = client.get("/admin/attention").text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    now = timeutil.now()
    db.get_db().jobs.insert_many([{"type": "x", "dedupe_key": f"x:{i}", "status": "failed", "run_at": now - timedelta(minutes=i), "attempts": 5, "payload": {"student_id": str(sid)}, "last_error": "e"} for i in range(120)])
    d1, d2, d3 = att(client, reason="job_failed"), att(client, reason="job_failed", page="2"), att(client, reason="job_failed", page="3")
    assert (d1["total"], d1["pages"]) == (120, 3) and [len(d["items"]) for d in (d1, d2, d3)] == [50, 50, 20] and att(client, reason="job_failed", page="99")["page"] == 3
    assert att(client, reason="nope")["total"] == att(client)["total"] and att(client, page="-5")["page"] == 1


def test_auth_cases(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        r = c.get("/admin/attention", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        assert c.get("/admin/api/attention").status_code == 401 and c.get("/admin/api/attention", headers={"X-App-Secret": "dev_app_secret"}).status_code == 401
        assert c.post("/admin/attention", follow_redirects=False).status_code in (401, 405)
        assert c.get("/admin/attention", headers=HA).status_code == 200


def test_json_matches_page_and_pipeline_badges(client):
    sid = enroll(phone="+919811110000", email="")
    drain()
    d = att(client)
    html = client.get("/admin/attention").text
    assert all(r["detail"].split(":")[0][:20] in html for r in d["items"]) and f"({d['total']} problem" in html
    pipe = client.get("/admin/api/students/stages", headers=HA).json()["students"][0]
    assert set(pipe["attention"]) <= {r["problem"] for r in d["items"]}


def test_constant_queries_and_speed_with_many_students(client, monkeypatch):
    now = timeutil.now()
    db.get_db().students.insert_many([{"student_name": f"S{i}", "parent_name": "P", "created_at": now - timedelta(hours=40), "link_sent_at": now - timedelta(hours=40)} for i in range(500)])
    calls = []
    for name in ("find", "find_one", "count_documents", "aggregate", "distinct"):
        real = getattr(Collection, name)
        monkeypatch.setattr(Collection, name, (lambda real, name: lambda self, *a, **k: (calls.append(name), real(self, *a, **k))[1])(real, name))
    t = time.perf_counter()
    r = client.get("/admin/attention")
    assert r.status_code == 200 and time.perf_counter() - t < 2 and "500 problems" in r.text
    n = len(calls)
    calls.clear()
    db.get_db().students.delete_many({"student_name": {"$regex": "^S[1-9]"}})
    client.get("/admin/attention")
    assert len(calls) == n and n <= 12, (n, len(calls))
