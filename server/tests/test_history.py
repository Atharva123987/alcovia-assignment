import time
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.collection import Collection

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import history as H
from app.services import onboarding_link as OL
from app.services.enrollment import enroll_student
from app.services.notify import notify
from app.workers import worker

HA = {"X-Admin-Password": "pw"}
AH = {"X-App-Secret": "dev_app_secret"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"})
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


def enroll(n=1, name="Riya", phone="+919811112345", email="m@example.com", student_phone=""):
    return enroll_student("trial", f"trial:h{n}", {"name": f"Parent{n}", "phone": phone, "email": email}, {"name": name, "phone": student_phone}).student["_id"]


def hist(client, sid, **p):
    r = client.get(f"/admin/api/students/{sid}/notifications", params=p, headers=HA)
    assert r.status_code == 200
    return r.json()


def outbox(client, **p):
    r = client.get("/admin/api/outbox", params=p, headers=HA)
    assert r.status_code == 200
    return r.json()


# ---------- full real flow ----------
def test_full_flow_history_in_order_with_channels_templates_and_ist_times(client):
    set_now(ist(10))
    sid = enroll(student_phone="+919822223456")
    drain()
    set_now(ist(14, 5)); drain(); drain()                                                  # form reminder 1
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.post(url, data={"parent_name": "Parent1", "student_name": "Riya", "student_phone": "+919822223456"}).status_code == 200
    set_now(ist(14, 10)); drain()                                                          # APK messages
    set_now(ist(19, 0)); drain(); drain()                                                  # install reminder 1 (due 18:10)
    d = hist(client, sid)
    got = [(n["template_key"], n["recipient_role"]) for n in d["notifications"]]
    keys = [n["idempotency_key"] for n in d["notifications"]]
    assert keys[0].startswith("onboard-link:") and any(k.startswith("form-reminder:") for k in keys) and any(k.startswith("app-link:") for k in keys) and any(k.startswith("install-reminder:") for k in keys)
    stamps = [n["created_at"] for n in d["notifications"]]
    assert stamps == sorted(stamps)                                                         # oldest first
    first = d["notifications"][0]
    assert first["created_at_ist"] == timeutil.fmt_ist(datetime.fromisoformat(first["created_at"])) and first["created_at_ist"].endswith("IST") and first["created_at_ist"].startswith("2026-12-14 10:")
    by = {n["idempotency_key"]: n for n in d["notifications"]}
    parent_phone = next(n for k, n in by.items() if k.startswith("onboard-link:") and k.endswith("parent:phone"))
    assert parent_phone["channel"] == "sms" and parent_phone["recipient"] == "+919811112345" and parent_phone["status"] == "delivered" and "https://app.alcovia.test/onboard/" in parent_phone["body"]
    assert any(n["recipient_role"] == "cro" for k, n in by.items() if k.startswith("onboard-link:"))
    student_msg = next(n for k, n in by.items() if k.startswith("app-link:") and k.endswith(":student"))
    assert student_msg["recipient"] == "+919822223456" and student_msg["recipient_role"] == "student"
    inst = next(n for k, n in by.items() if k.startswith("install-reminder:") and k.endswith(":1:student"))
    assert inst["template_key"] == "install_reminder_student" and inst["created_at_ist"].startswith("2026-12-14 19:")
    assert d["order"] == "asc" and hist(client, sid, order="desc")["notifications"][0]["idempotency_key"] == keys[-1]
    assert d["student"]["stage"] == "App link sent" and d["student"]["facts_ist"]["form_completed_at"].startswith("2026-12-14 14:")


# ---------- attempts / failures ----------
def test_fallback_chain_shows_every_attempt_with_reasons(client):
    sid = enroll(phone="+919811110000", email="ok@example.com")
    notify(sid, "parent", "demo", "apk_parent", "demo:chain")                              # default chain sms -> whatsapp -> email
    drain(); drain()
    n = next(x for x in hist(client, sid)["notifications"] if x["idempotency_key"] == "demo:chain")
    assert [(a["channel"], a["status"], a["reason"], a["kind"]) for a in n["attempt_log"]][:2] == [("sms", "failed", "invalid_number", "permanent"), ("whatsapp", "failed", "invalid_number", "permanent")]
    assert [(a["channel"], a["status"]) for a in n["attempt_log"]][2] == ("email", "delivered")
    assert n["status"] == "delivered" and n["channel"] == "email" and n["recipient"] == "ok@example.com" and n["attempts"] == 3 and n["had_problem"]
    assert all(a["at_ist"].endswith("IST") for a in n["attempt_log"])
    page = client.get(f"/admin/students/{sid}").text
    assert "3 attempts" in page and "invalid_number" in page and "whatsapp" in page


def test_failed_rows_show_the_failure_reason(client):
    sid = enroll(phone="+919811110000", email="")
    drain()
    failed = [n for n in hist(client, sid)["notifications"] if n["status"] == "failed"]
    assert failed and all(n["failure_reason"] for n in failed)
    page = client.get(f"/admin/students/{sid}").text
    assert ">failed<" in page and failed[0]["failure_reason"] in page
    assert "delivery_failed" in hist(client, sid)["student"]["attention"]


def test_transient_failure_shows_two_attempts(client):
    set_now(ist(10))
    sid = enroll(phone="+919811119999", email="")
    notify(sid, "parent", "demo", "apk_parent", "demo:transient", channels=["sms"])
    drain()
    set_now(ist(10, 2)); drain(); drain()
    n = next(x for x in hist(client, sid)["notifications"] if x["idempotency_key"] == "demo:transient")
    assert n["attempts"] == 2 and [a["status"] for a in n["attempt_log"]] == ["failed", "delivered"] and n["attempt_log"][0]["kind"] == "transient" and n["status"] == "delivered"


def test_manual_flag_is_displayed_when_present(client):
    sid = enroll()
    drain()
    db.get_db().notifications.update_one({"student_id": sid, "idempotency_key": {"$regex": "^onboard-link"}}, {"$set": {"manual": True}})
    assert any(n["manual"] for n in hist(client, sid)["notifications"])
    assert "manual resend" in client.get(f"/admin/students/{sid}").text
    assert "manual resend" not in client.get(f"/admin/students/{enroll(2)}").text


# ---------- upcoming ----------
def test_upcoming_jobs_with_ist_run_at_including_quiet_hours_push(client):
    set_now(ist(18, 0))
    sid = enroll()
    drain()                                                                                 # link sent at 18:00 -> reminder 1 due 22:00 -> pushed to 08:00
    d = hist(client, sid)
    job = next(j for j in d["upcoming"] if j["type"] == "form_reminder")
    assert job["status"] == "pending" and job["run_at_ist"] == "2026-12-15 08:00 IST" and job["n"] == 1 and job["attempts"] == 0
    page = client.get(f"/admin/students/{sid}").text
    assert "2026-12-15 08:00 IST" in page and "form_reminder #1" in page
    assert not any(j["type"] == "send_onboarding_link" for j in d["upcoming"])             # done jobs are not "upcoming"


def test_failed_jobs_appear_and_link_to_attention(client):
    sid = enroll()
    db.get_db().jobs.insert_one({"type": "send_app_link", "dedupe_key": f"send_app_link:{sid}", "status": "failed", "run_at": timeutil.now(), "attempts": 5, "max_attempts": 5,
                                 "payload": {"student_id": str(sid)}, "last_error": "boom <b>x</b>"})
    d = hist(client, sid)
    assert any(j["status"] == "failed" and j["last_error"] == "boom <b>x</b>" for j in d["upcoming"])
    page = client.get(f"/admin/students/{sid}").text
    assert "needs attention" in page and "boom &lt;b&gt;x&lt;/b&gt;" in page


# ---------- student page basics ----------
def test_summary_fields_and_empty_state(client):
    sid = db.get_db().students.insert_one({"student_name": "Lonely", "parent_name": "P", "parent_phone": "+919811112345", "source": "razorpay", "cro_id": "cro_1", "created_at": timeutil.now()}).inserted_id
    page = client.get(f"/admin/students/{sid}").text
    assert "Lonely" in page and "Triggered" in page and "razorpay" in page and "Asha Verma" in page and "No notifications yet" in page and "Nothing scheduled" in page and "form 0/6" in page


def test_unknown_and_malformed_ids_404(client):
    for bad in (str(ObjectId()), "nope", "123", "zzzzzzzzzzzzzzzzzzzzzzzz", "%27%20or%201"):
        r = client.get(f"/admin/students/{bad}")
        assert r.status_code == 404 and "does not exist" in r.text
        assert client.get(f"/admin/api/students/{bad}/notifications", headers=HA).status_code == 404


def test_no_cross_student_leakage(client):
    a = enroll(1, "Alice", phone="+919811112345", email="alice@example.com")
    b = enroll(2, "Bobby", phone="+919833334444", email="bobby@example.com")
    drain()
    pa, pb = client.get(f"/admin/students/{a}").text, client.get(f"/admin/students/{b}").text
    assert "alice@example.com" in pa and "bobby@example.com" not in pa and "+919833334444" not in pa and "Bobby" not in pa
    assert "bobby@example.com" in pb and "alice@example.com" not in pb and "+919811112345" not in pb and "Alice" not in pb
    assert all(n["student_id"] == str(a) for n in hist(client, a)["notifications"])


def test_autoescape_in_names_and_bodies(client):
    xss = "<script>alert(1)</script>"
    sid = enroll(name=xss)
    drain()
    db.get_db().notifications.update_many({"student_id": sid}, {"$set": {"body": f"hello {xss}"}})
    for url in (f"/admin/students/{sid}", "/admin/outbox"):
        page = client.get(url).text
        assert xss not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_ist_filter_is_timezone_independent():
    utc = datetime(2026, 12, 14, 4, 30, tzinfo=timezone.utc)
    assert H.ist(utc) == "2026-12-14 10:00 IST" and H.ist(datetime(2026, 12, 14, 4, 30)) == "2026-12-14 10:00 IST"          # naive Mongo value = UTC
    assert H.ist(datetime(2026, 12, 14, 10, 0, tzinfo=IST)) == "2026-12-14 10:00 IST" and H.ist(None) is None and H.ist("x") is None
    assert H.ist(datetime(2026, 6, 30, 20, 0, tzinfo=timezone.utc)) == "2026-07-01 01:30 IST"


# ---------- outbox ----------
def seed_rows(n, students=1, **over):
    now = timeutil.now()
    sids = [db.get_db().students.insert_one({"student_name": f"S{i}", "parent_name": "P", "created_at": now}).inserted_id for i in range(students)]
    rows = []
    for i in range(n):
        rows.append({"idempotency_key": f"seed:{ObjectId()}", "student_id": sids[i % students], "recipient_role": "parent", "kind": "demo", "template_key": "apk_parent",
                     "body": f"message {i}", "status": "delivered", "channel_idx": 0, "channel_used": "sms", "channels": [{"channel": "sms", "to": f"+9198111{i:05d}"}],
                     "attempts": 1, "attempt_log": [{"attempt": 1, "channel": "sms", "attempt_in_channel": 1, "recipient": f"+9198111{i:05d}", "status": "delivered", "kind": None, "reason": None, "at": now}],
                     "created_at": now - timedelta(seconds=n - i), **over})
    db.get_db().notifications.insert_many(rows)
    return sids


def test_outbox_filters_and_combinations(client):
    a, b = enroll(1, "Alice", phone="+919811110000", email=""), enroll(2, "Bobby", phone="+919833334444", email="bob@example.com")
    drain()
    allr = outbox(client)
    assert allr["total"] == len(allr["notifications"]) and [n["created_at"] for n in allr["notifications"]] == sorted((n["created_at"] for n in allr["notifications"]), reverse=True)
    assert {n["student_name"] for n in allr["notifications"]} == {"Alice", "Bobby"}
    failed = outbox(client, status="failed")
    assert failed["total"] >= 1 and all(n["status"] == "failed" for n in failed["notifications"])
    assert all(n["student_id"] == str(a) for n in failed["notifications"])
    assert {n["status"] for n in outbox(client, status="delivered")["notifications"]} == {"delivered"}
    email = outbox(client, channel="email")
    assert email["total"] >= 1 and all("email" in [x["channel"] for x in n["attempt_log"]] for n in email["notifications"])
    tpl = outbox(client, template=allr["notifications"][0]["template_key"])
    assert tpl["total"] >= 1 and all(n["template_key"] == allr["notifications"][0]["template_key"] for n in tpl["notifications"])
    only_b = outbox(client, student=str(b))
    assert only_b["total"] >= 1 and all(n["student_id"] == str(b) for n in only_b["notifications"])
    assert outbox(client, student=str(b), status="failed")["total"] == 0
    assert outbox(client, student=str(b), channel="email", template="nope")["total"] == 0
    q = outbox(client, q="bob@example.com")
    assert q["total"] >= 1 and all(n["student_id"] == str(b) for n in q["notifications"])
    assert outbox(client, q="+919833334444", channel="sms", student=str(b))["total"] >= 1


def test_outbox_search_is_literal_not_regex(client):
    sids = seed_rows(3)
    db.get_db().notifications.update_one({"body": "message 0"}, {"$set": {"body": "price (a.b) [x]+ $5"}})
    for needle, expect in (("(a.b)", 1), (".*", 0), ("[x]+", 1), ("$5", 1), ("a.b", 1), ("a?b", 0), ("\\", 0), ("MESSAGE 1", 1)):
        assert outbox(client, q=needle)["total"] == expect, needle


def test_outbox_bad_params_are_safe(client):
    seed_rows(5)
    base = outbox(client)["total"]
    for bad in ({"status": "nope"}, {"channel": "pigeon"}, {"student": "zzz"}, {"student": "x" * 24}, {"page": "abc"}, {"page": "-1"}, {"page": "0"}, {"q": "x" * 500}):
        r = client.get("/admin/api/outbox", params=bad, headers=HA)
        assert r.status_code == 200, bad
    assert outbox(client, status="nope")["total"] == base and outbox(client, page="99")["page"] == 1
    assert client.get("/admin/outbox", params={"status": "<script>", "q": "<b>", "student": "'"}).status_code == 200


def test_outbox_pagination_120_rows(client):
    seed_rows(120, students=3)
    d1, d2, d3 = outbox(client), outbox(client, page="2"), outbox(client, page="3")
    assert (d1["total"], d1["pages"]) == (120, 3) and [len(d["notifications"]) for d in (d1, d2, d3)] == [50, 50, 20]
    ids = [n["id"] for d in (d1, d2, d3) for n in d["notifications"]]
    assert len(set(ids)) == 120 and outbox(client, page="9")["page"] == 3
    html = client.get("/admin/outbox?page=2").text
    assert "Page 2 of 3" in html and "Previous" in html and "Next" in html


def test_outbox_empty_states(client):
    assert "outbox is empty" in client.get("/admin/outbox").text
    seed_rows(1)
    assert "No messages match" in client.get("/admin/outbox", params={"q": "zzz"}).text


def test_outbox_constant_query_count_for_1000_notifications_100_students(client, monkeypatch):
    seed_rows(1000, students=100)
    calls = []
    for name in ("find", "find_one", "count_documents", "aggregate", "distinct"):
        real = getattr(Collection, name)
        monkeypatch.setattr(Collection, name, (lambda real, name: lambda self, *a, **k: (calls.append(name), real(self, *a, **k))[1])(real, name))
    t = time.perf_counter()
    r = client.get("/admin/outbox")
    assert r.status_code == 200 and time.perf_counter() - t < 2 and "Page 1 of 20" in r.text
    n1 = len(calls)
    calls.clear()
    client.get("/admin/outbox", params={"page": "7", "q": "message"})
    assert len(calls) == n1 and n1 <= 6, (n1, len(calls))
    calls.clear()
    sid = db.get_db().students.find_one()["_id"]
    client.get(f"/admin/students/{sid}")
    assert len(calls) <= 20                                                                  # constant: does not grow with the notification count


def test_html_shows_rows_and_status_cues_and_nav(client):
    enroll(1, "Alice", phone="+919811110000", email="")
    enroll(2, "Bobby")
    drain()
    html = client.get("/admin/outbox").text
    assert 'href="/admin/outbox">Outbox</a>' in html and "Alice</a>" in html and "background:#fde0e0" in html and "background:#e0f5e4" in html and "<details>" in html
    j = outbox(client)
    for n in j["notifications"]:
        assert n["created_at_ist"] in html


# ---------- auth ----------
def test_auth_cases(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        sid = str(ObjectId())
        for path in ("/admin/outbox", f"/admin/students/{sid}"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        for path in ("/admin/api/outbox", f"/admin/api/students/{sid}/notifications"):
            assert c.get(path).status_code == 401 and c.get(path, headers=AH).status_code == 401
        assert c.post("/admin/outbox", follow_redirects=False).status_code in (401, 405)
        assert c.get("/admin/outbox", headers=HA).status_code == 200
        c.post("/admin/login", data={"password": "pw"})
        assert c.get("/admin/outbox").status_code == 200


def test_json_and_html_agree(client):
    sid = enroll()
    drain()
    d = hist(client, sid)
    page = client.get(f"/admin/students/{sid}").text
    for n in d["notifications"]:
        assert n["idempotency_key"] in page and n["created_at_ist"] in page
    ob = outbox(client)
    html = client.get("/admin/outbox").text
    assert f"({ob['total']} messages" in html and all(n["idempotency_key"] != "" for n in ob["notifications"])
