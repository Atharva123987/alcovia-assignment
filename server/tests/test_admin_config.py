import re
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.db.seed import seed
from app.main import app
from app.services import settings as S
from app.services import templates as T
from app.services.enrollment import enroll_student
from app.workers import worker

HA = {"X-Admin-Password": "pw"}
GOOD = {
    "reminder_interval_hours": "4",
    "max_reminders": "6",
    "quiet_start": "20:00",
    "quiet_end": "08:00",
    "link_ttl_hours": "72",
    "inactivity_days": "1",
    "stuck_threshold_hours": "24",
    "apk_url": "https://alcovia.example/app.apk",
}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"})
        yield c


def ist(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def set_now(dt):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": int((dt - timeutil.real_now()).total_seconds() * 1000)}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def cfg(client, **over):
    return client.post("/admin/config", data=GOOD | {k: str(v) for k, v in over.items()}, follow_redirects=False)


def stored():
    return db.get_db().settings.find_one({"_id": "config"})


# ---------- settings page ----------
def test_settings_page_shows_current_values_help_and_defaults(client):
    S.update_settings({"reminder_interval_hours": 3, "apk_url": "https://x.example/a.apk"})
    h = client.get("/admin/config").text
    assert 'name="reminder_interval_hours" value="3"' in h and 'value="https://x.example/a.apk"' in h and 'name="quiet_start" value="20:00"' in h
    assert "default 4" in h and "affects only reminders scheduled AFTER" in h and "IST" in h
    for key in S.DEFAULTS:
        assert f'name="{key}"' in h
    assert 'href="/admin/config">Settings</a>' in h and 'href="/admin/templates">Templates</a>' in h


def test_valid_save_updates_and_flashes(client):
    r = cfg(client, reminder_interval_hours=2.5, max_reminders=3, quiet_start="21:30", apk_url="https://y.example/z.apk")
    assert r.status_code == 303 and r.headers["location"] == "/admin/config?saved=1"
    s = S.get_settings()
    assert (s["reminder_interval_hours"], s["max_reminders"], s["quiet_start"], s["apk_url"]) == (2.5, 3, "21:30", "https://y.example/z.apk")
    assert "Saved." in client.get(r.headers["location"]).text
    assert cfg(client, reminder_interval_hours="4.0").status_code == 303 and S.get_settings()["reminder_interval_hours"] == 4


@pytest.mark.parametrize(
    "over,needle",
    [
        ({"reminder_interval_hours": "0"}, "reminder_interval_hours"),
        ({"reminder_interval_hours": "-3"}, "reminder_interval_hours"),
        ({"reminder_interval_hours": "abc"}, "must be a number"),
        ({"max_reminders": "2.5"}, "whole number"),
        ({"max_reminders": "0"}, "between 1 and 20"),
        ({"quiet_start": "25:00"}, "HH:MM"),
        ({"quiet_end": "8am"}, "HH:MM"),
        ({"quiet_start": "09:00", "quiet_end": "09:00"}, "must differ"),
        ({"apk_url": "ftp://x"}, "http(s) URL"),
        ({"apk_url": "not a url"}, "http(s) URL"),
        ({"link_ttl_hours": "1000"}, "link_ttl_hours"),
        ({"inactivity_days": ""}, "inactivity_days"),
    ],
)
def test_invalid_values_400_inline_nothing_saved_values_kept(client, over, needle):
    before = stored()
    bad = {"link_ttl_hours": "100", "stuck_threshold_hours": "30"} | over  # a valid change alongside an invalid one: all or nothing
    r = cfg(client, **bad)
    assert r.status_code == 400 and needle in r.text and 'role="alert"' in r.text
    assert stored() == before
    k = next(iter(over))
    assert re.search(rf'name="{k}" value="{re.escape(over[k])}"', r.text)  # entered value kept
    assert 'name="stuck_threshold_hours" value="30"' in r.text


def test_script_in_entered_value_is_escaped(client):
    r = cfg(client, apk_url='"><script>alert(1)</script>')
    assert r.status_code == 400 and "<script>alert(1)</script>" not in r.text


def test_json_settings_api_unchanged(client):
    assert client.get("/admin/settings", headers=HA).json()["max_reminders"] == 6
    assert client.put("/admin/settings", headers=HA, json={"max_reminders": 4}).json()["max_reminders"] == 4
    assert client.put("/admin/settings", headers=HA, json={"max_reminders": 0}).status_code == 422
    assert client.get("/admin/settings").status_code == 401


def test_interval_change_takes_effect_for_next_reminder_without_restart(client):
    set_now(ist(10))
    assert cfg(client, reminder_interval_hours=1).status_code == 303
    out = client.post("/admin/demo/payment", data={"payment_id": "pay_abcdef123", "parent_name": "P", "parent_phone": "+919811112345", "parent_email": "", "student_name": "Riya", "student_phone": ""})
    sid = ObjectId(re.search(r"/admin/students/([0-9a-f]{24})", out.text).group(1))
    drain()
    j = db.get_db().jobs.find_one({"type": "form_reminder"})
    assert timedelta(minutes=59) < j["run_at"] - db.get_db().students.find_one({"_id": sid})["link_sent_at"] <= timedelta(hours=1, seconds=2)
    client.post("/admin/demo/clock", data={"hours": "1"})
    drain()
    drain()
    assert db.get_db().students.find_one({"_id": sid})["form_reminders_sent"] == 1
    n2 = db.get_db().jobs.find_one({"type": "form_reminder", "payload.n": 2})
    sent = db.get_db().students.find_one({"_id": sid})["last_form_reminder_at"]
    assert n2["run_at"] - sent <= timedelta(hours=1, seconds=5)  # the next gap is 1h too


# ---------- demo tools ----------
def test_demo_clock_buttons_and_ist_display(client):
    h = client.get("/admin/demo").text
    assert "DEMO ONLY" in h and "Advance +4h" in h and "Reset to real time" in h
    a = timeutil.now()
    r = client.post("/admin/demo/clock", data={"hours": "4"})
    assert r.status_code == 200 and "Advanced the app clock by 4h" in r.text
    assert timedelta(hours=3, minutes=59) < timeutil.now() - a < timedelta(hours=4, minutes=1)
    assert timeutil.fmt_ist(timeutil.now()) in r.text or timeutil.fmt_ist(timeutil.now() - timedelta(seconds=1)) in r.text or "IST" in r.text
    assert timeutil.get_offset_ms() > 3 * 3_600_000
    client.post("/admin/demo/clock", data={"hours": "24"})
    assert timeutil.get_offset_ms() > 27 * 3_600_000
    r = client.post("/admin/demo/clock", data={"action": "reset"})
    assert "Clock reset" in r.text and abs(timeutil.get_offset_ms()) < 1000
    for bad in ("", "abc", "-1", "0", "nan", "99999"):
        assert client.post("/admin/demo/clock", data={"hours": bad}).status_code == 400


def test_demo_payment_creates_one_student_and_double_submit_is_idempotent(client):
    page = client.get("/admin/demo").text
    pid = re.search(r'name="payment_id" value="([^"]+)"', page).group(1)
    assert pid != re.search(r'name="payment_id" value="([^"]+)"', client.get("/admin/demo").text).group(1)  # fresh id per render
    data = {"payment_id": pid, "parent_name": "Demo Parent", "parent_phone": "+919811112345", "parent_email": "d@example.com", "student_name": "Kid", "student_phone": ""}
    r1, r2 = client.post("/admin/demo/payment", data=data), client.post("/admin/demo/payment", data=data)
    assert r1.status_code == r2.status_code == 200 and "student created" in r1.text and "already processed" in r2.text
    assert db.get_db().students.count_documents({"source": "razorpay"}) == 1
    sid = re.search(r"/admin/students/([0-9a-f]{24})", r1.text).group(1)
    assert sid in r2.text and client.get(f"/admin/students/{sid}").status_code == 200
    bad = client.post("/admin/demo/payment", data=data | {"payment_id": "pay_other12345", "parent_phone": "", "parent_email": ""})
    assert bad.status_code == 400 and db.get_db().students.count_documents({}) == 1
    assert client.post("/admin/demo/payment", data=data | {"payment_id": "x y"}).status_code == 400


def test_demo_first_login_and_worker(client):
    sid = enroll_student("trial", "trial:cfg1", {"name": "P", "phone": "+919811112345", "email": ""}, {"name": "K", "phone": ""}).student["_id"]
    assert db.get_db().jobs.count_documents({"status": "pending"}) > 0
    assert "Worker ran" in client.post("/admin/demo/worker").text and db.get_db().students.find_one({"_id": sid}).get("link_sent_at")
    r = client.post("/admin/demo/first-login", data={"student_id": str(sid)})
    assert "First login recorded" in r.text and db.get_db().students.find_one({"_id": sid}).get("first_app_login_at")
    assert "Already logged in" in client.post("/admin/demo/first-login", data={"student_id": str(sid)}).text
    assert client.post("/admin/demo/first-login", data={"student_id": "zzz"}).status_code == 400
    assert client.post("/admin/demo/first-login", data={"student_id": str(ObjectId())}).status_code == 404


# ---------- templates ----------
def test_every_default_template_passes_its_own_validation_and_lists_all(client):
    for k, body in T.DEFAULT_TEMPLATES.items():
        assert T.validate_body(k, body) == [], k
    h = client.get("/admin/templates").text
    for k in T.DEFAULT_TEMPLATES:
        assert f"/admin/templates/{k}" in h


def edit(client, key, body, action="save"):
    return client.post(f"/admin/templates/{key}", data={"body": body, "action": action}, follow_redirects=False)


def test_edit_page_shows_allowed_placeholders_and_default(client):
    h = client.get("/admin/templates/link").text
    assert "{{link}}" in h and "{{ttl_hours}}" in h and "{{parent_name}}" in h and "{{apk_url}}" not in h and "seeded default" in h and "Reset to default" in h
    assert client.get("/admin/templates/nope").status_code == 404


@pytest.mark.parametrize(
    "body,needle",
    [
        ("Hi {{foo}}", "Unknown placeholder(s): {{foo}}"),
        ("Hi {{link}", "Unbalanced"),
        ("Hi {{ }}", "Unbalanced"),
        ("Hi }} there", "Unbalanced"),
        ("Hi {{a b}}", "Unbalanced"),
        ("   ", "cannot be empty"),
        ("", "cannot be empty"),
        ("x" * 1001, "limit is 1000"),
        ("Hi\x00 {{link}}", "control characters"),
        ("Hi {{apk_url}}", "Unknown placeholder"),
    ],
)
def test_invalid_template_bodies_rejected_and_not_saved(client, body, needle):
    r = edit(client, "link", body)
    assert r.status_code == 400 and needle in r.text
    assert db.get_db().templates.find_one({"key": "link"})["body"] == T.DEFAULT_TEMPLATES["link"]
    assert 'role="alert"' in r.text


def test_valid_edit_changes_next_message_not_existing_rows_and_shows_ist_updated_at(client):
    set_now(ist(10))
    sid = enroll_student("trial", "trial:cfg2", {"name": "Meera", "phone": "+919811112345", "email": ""}, {"name": "Riya", "phone": ""}).student["_id"]
    drain()
    old = db.get_db().notifications.find_one({"idempotency_key": f"onboard-link:{sid}:parent:phone"})["body"]
    new_body = "NEW TEXT for {{student_name}}: {{ link }}"
    r = edit(client, "link", new_body)
    assert r.status_code == 303 and "flash=saved" in r.headers["location"]
    page = client.get(r.headers["location"]).text
    assert "Saved. The NEXT message" in page and "2026-12-14 10:" in page and "IST" in page and "never (seeded default)" not in page
    assert db.get_db().notifications.find_one({"idempotency_key": f"onboard-link:{sid}:parent:phone"})["body"] == old  # sent row untouched
    assert "NEW TEXT" not in old
    sid2 = enroll_student("trial", "trial:cfg3", {"name": "Neha", "phone": "+919811112346", "email": ""}, {"name": "Tara", "phone": ""}).student["_id"]
    drain()
    b = db.get_db().notifications.find_one({"idempotency_key": f"onboard-link:{sid2}:parent:phone"})["body"]
    assert b.startswith("NEW TEXT for Tara: https://app.alcovia.test/onboard/")
    assert "edited" in client.get("/admin/templates").text


def test_preview_renders_sample_data_and_does_not_save(client):
    r = edit(client, "link_reminder_parent", "Hey {{parent_name}}, #{{n}} of {{max}} for {{student_name}} {{link}}", action="preview")
    assert r.status_code == 200 and "Hey Meera Sharma, #2 of 6 for Riya https://app.example/onboard/SAMPLE-TOKEN" in r.text
    assert db.get_db().templates.find_one({"key": "link_reminder_parent"}).get("updated_at") is None
    assert db.get_db().templates.find_one({"key": "link_reminder_parent"})["body"] == T.DEFAULT_TEMPLATES["link_reminder_parent"]
    bad = edit(client, "link_reminder_parent", "{{nope}}", action="preview")
    assert "Unknown placeholder" in bad.text and "Preview (sample data" not in bad.text
    assert "Hey Meera" in r.text and "<textarea" in r.text


def test_reset_restores_default_and_reseed_never_overwrites_edits(client):
    edit(client, "nudge_student", "custom {{student_name}}")
    seed(db.get_db())
    seed(db.get_db())
    assert db.get_db().templates.find_one({"key": "nudge_student"})["body"] == "custom {{student_name}}"  # regression: seeds never overwrite
    r = client.post("/admin/templates/nudge_student", data={"action": "reset"}, follow_redirects=False)
    assert r.status_code == 303 and "flash=reset" in r.headers["location"]
    row = db.get_db().templates.find_one({"key": "nudge_student"})
    assert row["body"] == T.DEFAULT_TEMPLATES["nudge_student"] and row["updated_at"]
    assert "Reset to the default text" in client.get(r.headers["location"]).text and T.render("nudge_student", {"student_name": "Z"}).startswith("Hi Z, don't forget")
    assert client.post("/admin/templates/nope", data={"action": "reset"}).status_code == 404


def test_template_text_is_escaped_on_display(client):
    db.get_db().templates.update_one({"key": "nudge_parent"}, {"$set": {"body": "<script>alert(1)</script> {{student_name}}"}})
    for url in ("/admin/templates", "/admin/templates/nudge_parent"):
        h = client.get(url).text
        assert "<script>alert(1)</script>" not in h and "&lt;script&gt;" in h
    r = edit(client, "nudge_parent", "<b>hi</b> {{student_name}}", action="preview")
    assert "<b>hi</b>" not in r.text and "&lt;b&gt;hi&lt;/b&gt;" in r.text


# ---------- auth ----------
def test_auth(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        for path in ("/admin/config", "/admin/templates", "/admin/templates/link", "/admin/demo"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/admin/login", path
            assert c.get(path, headers=HA).status_code == 200
        for path in ("/admin/config", "/admin/templates/link", "/admin/demo/clock", "/admin/demo/payment", "/admin/demo/first-login", "/admin/demo/worker"):
            assert c.post(path, data={"body": "x", "hours": "4"}, follow_redirects=False).status_code == 401, path
        assert S.get_settings()["max_reminders"] == 6 and timeutil.get_offset_ms() == 0 and db.get_db().students.count_documents({}) == 0
        assert c.post("/admin/demo/clock", data={"hours": "1"}, headers=HA).status_code == 200
