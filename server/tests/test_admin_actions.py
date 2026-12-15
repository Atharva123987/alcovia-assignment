import re
from datetime import datetime, timedelta

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import admin_actions as AA
from app.services import onboarding_link as OL
from app.services.app_events import record_first_login
from app.services.enrollment import enroll_student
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


def ist(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def set_now(dt):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"clock_offset_ms": int((dt - timeutil.real_now()).total_seconds() * 1000)}})


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


def enroll(n=1, phone="+919811112345", email="m@example.com", student_phone="", name="Riya"):
    return enroll_student("trial", f"trial:x{n}", {"name": f"Parent{n}", "phone": phone, "email": email}, {"name": name, "phone": student_phone}).student["_id"]


def stu(sid):
    return db.get_db().students.find_one({"_id": sid})


def rows(sid, prefix=""):
    return list(db.get_db().notifications.find({"student_id": sid, "idempotency_key": {"$regex": f"^{prefix}"}}).sort("created_at", 1))


def page(client, sid):
    r = client.get(f"/admin/students/{sid}")
    assert r.status_code == 200
    return r.text


def token_of(html):
    return re.search(r'name="click_token" value="([^"]+)"', html).group(1)


def post(client, sid, action, **form):
    return client.post(f"/admin/students/{sid}/{action}", data=form, follow_redirects=False)


def sent_forms(sid):
    return stu(sid).get("form_reminders_sent", 0)


def complete_form(client, sid, student_phone=""):
    url = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.post(url, data={"parent_name": "P", "student_name": "Riya", "student_phone": student_phone}).status_code == 200
    drain()


# ---------- pause ----------
def test_paused_student_gets_no_form_reminders_after_clock_passes_due_times(client):
    set_now(ist(10))
    sid = enroll(); drain()
    assert post(client, sid, "pause").status_code == 303 and stu(sid)["paused"] is True
    for h in (15, 20, 24 + 12, 48 + 12):
        set_now(ist(10) + timedelta(hours=h)); drain(); drain()
    assert sent_forms(sid) == 0 and rows(sid, "form-reminder") == []
    assert stu(sid)["form_reminder_skipped_n"] == 1
    assert not db.get_db().jobs.count_documents({"type": "form_reminder", "status": {"$in": ["pending", "running"]}})   # nothing rescheduled


def test_paused_student_gets_no_install_reminders(client):
    set_now(ist(10))
    sid = enroll(); drain(); complete_form(client, sid)
    assert stu(sid).get("app_link_sent_at")
    AA.pause(sid)
    set_now(ist(10) + timedelta(days=3)); drain(); drain()
    assert stu(sid).get("install_reminders_sent", 0) == 0 and rows(sid, "install-reminder") == []


def test_pause_and_resume_are_idempotent(client):
    sid = enroll(); drain()
    a, b = AA.pause(sid), AA.pause(sid)
    assert a["changed"] and not b["changed"] and "Already paused" in b["message"]
    assert [x["action"] for x in AA.list_actions(sid)] == ["pause"]
    set_now(ist(10))
    c, d = AA.resume(sid), AA.resume(sid)
    assert c["changed"] and not d["changed"] and "Not paused" in d["message"]
    assert sorted(x["action"] for x in AA.list_actions(sid)) == ["pause", "resume"]
    assert db.get_db().jobs.count_documents({"type": "form_reminder"}) == 1
    s = stu(sid)
    assert s["paused"] is False and s["paused_by"] == "admin" and s["paused_at"] and s["resumed_at"]


# ---------- resume ----------
def test_resume_after_3_days_sends_exactly_one_reminder_no_burst(client):
    set_now(ist(10))
    sid = enroll(); drain()
    AA.pause(sid)
    set_now(ist(10) + timedelta(days=3, hours=1)); drain(); drain()          # 4h reminder was due ~3 days ago: skipped
    assert sent_forms(sid) == 0
    r = AA.resume(sid)
    run_at = datetime.fromisoformat(r["scheduled"]["form"])
    assert run_at > timeutil.now() and timedelta(hours=3, minutes=59) <= run_at - timeutil.now() <= timedelta(hours=4, seconds=5) or run_at.astimezone(IST).hour == 8
    drain(); assert sent_forms(sid) == 0                                      # not sent immediately
    set_now(ist(10) + timedelta(days=3, hours=6)); drain(); drain()
    assert sent_forms(sid) == 1 and len(rows(sid, "form-reminder:")) == 3     # phone + email + cro, ONE reminder
    assert stu(sid)["form_reminders_sent"] == 1


def test_resume_at_night_pushes_to_8am_ist(client):
    set_now(ist(10))
    sid = enroll(); drain()
    AA.pause(sid)
    set_now(ist(18, 30, day=14)); drain()
    r = AA.resume(sid)                                                       # 18:30 + 4h = 22:30 -> quiet -> 08:00 next day
    run_at = datetime.fromisoformat(r["scheduled"]["form"]).astimezone(IST)
    assert (run_at.day, run_at.hour, run_at.minute) == (15, 8, 0)
    assert "2026-12-15 08:00 IST" in page(client, sid)


def test_resume_schedules_install_reminder_for_awaiting_install_student(client):
    set_now(ist(10))
    sid = enroll(); drain(); complete_form(client, sid)
    AA.pause(sid); set_now(ist(10) + timedelta(days=2)); drain(); drain()
    assert stu(sid).get("install_reminders_sent", 0) == 0
    r = AA.resume(sid)
    assert "install" in r["scheduled"] and "form" not in r["scheduled"]         # form is done: only the install kind
    set_now(timeutil.now() + timedelta(hours=14)); drain(); drain()
    assert stu(sid)["install_reminders_sent"] == 1


def test_resume_schedules_nothing_when_done_escalated_max_or_not_started(client):
    s_done = enroll(1); drain(); complete_form(client, s_done)
    record_first_login(s_done)
    AA.pause(s_done); r = AA.resume(s_done)
    assert r["changed"] and r["scheduled"] == {} and "no reminder is due" in r["message"]
    s_esc = enroll(2); drain()
    db.get_db().students.update_one({"_id": s_esc}, {"$set": {"escalations": {"form": {"at": timeutil.now(), "reminders_sent": 6}}, "form_reminders_sent": 6}})
    AA.pause(s_esc); assert AA.resume(s_esc)["scheduled"] == {}
    s_max = enroll(3); drain()
    db.get_db().students.update_one({"_id": s_max}, {"$set": {"form_reminders_sent": 6}})
    AA.pause(s_max); assert AA.resume(s_max)["scheduled"] == {}
    s_new = db.get_db().students.insert_one({"student_name": "N", "parent_name": "P", "parent_phone": "+919811112345", "created_at": timeutil.now()}).inserted_id
    AA.pause(s_new); assert AA.resume(s_new)["scheduled"] == {}                  # nothing started
    assert db.get_db().jobs.count_documents({"dedupe_key": {"$regex": f"{s_new}"}}) == 0


def test_pause_does_not_block_first_messages_already_queued(client):
    sid = enroll()
    AA.pause(sid)                                                               # paused before the link job ran
    drain()
    assert len(rows(sid, "onboard-link:")) == 3 and stu(sid).get("link_sent_at")


# ---------- resend ----------
def test_resend_in_link_stage_issues_new_link_and_kills_old_one(client):
    sid = enroll(); drain()
    old = OL.latest_sent_url(sid).replace("https://app.alcovia.test", "")
    assert client.get(old).status_code == 200
    h = page(client, sid)
    assert "Resend onboarding link" in h
    r = post(client, sid, "resend", click_token=token_of(h))
    assert r.status_code == 303 and "flash=resent&n=2" in r.headers["location"]
    new_rows = [x for x in rows(sid) if ":manual:" in x["idempotency_key"]]
    assert len(new_rows) == 2 and all(x["manual"] is True and x["manual_by"] == "admin" for x in new_rows)
    new = re.search(r"/onboard/[A-Za-z0-9_-]+", new_rows[0]["body"]).group(0)
    assert new != old and client.get(old).status_code == 404 and client.get(new).status_code == 200
    drain()
    assert {x["status"] for x in rows(sid, "onboard-link:" + str(sid) + ":manual")} == {"delivered"}
    assert OL.latest_sent_url(sid).endswith(new)                                # later reminders reuse the NEW link, not a fresh one
    p = page(client, sid)
    assert "manual resend" in p and "Resent: 2 message(s) queued" not in p


def test_later_reminder_uses_manual_link_without_reissuing(client):
    set_now(ist(10))
    sid = enroll(); drain()
    AA.resend(sid, "tok-aaaaaaaa"); drain()
    new = OL.latest_sent_url(sid)
    n_links = db.get_db().onboarding_links.count_documents({"student_id": sid})
    set_now(ist(15)); drain(); drain()
    assert sent_forms(sid) == 1 and new in rows(sid, "form-reminder:")[0]["body"] and db.get_db().onboarding_links.count_documents({"student_id": sid}) == n_links


def test_resend_apk_stage_and_student_number(client):
    sid = enroll(student_phone="+919822223456"); drain(); complete_form(client, sid, "+919822223456")
    assert "Resend app (APK) link" in page(client, sid)
    r = AA.resend(sid, "tok-bbbbbbbb")
    assert r["sent"] == 2 and r["step"] == "apk"
    m = rows(sid, "app-link:" + str(sid) + ":manual")
    assert {x["recipient_role"] for x in m} == {"parent", "student"} and all(x["manual"] for x in m) and all("http" in x["body"] for x in m)
    drain()
    assert all(x["status"] == "delivered" for x in rows(sid, "app-link:" + str(sid) + ":manual"))
    assert len(rows(sid, "app-link:" + str(sid) + ":parent")) == 1                # the original is untouched


def test_nothing_to_resend_for_installed_and_onboarded(client):
    sid = enroll(); drain(); complete_form(client, sid); record_first_login(sid)
    h = page(client, sid)
    assert "Nothing to resend for this stage" in h and 'name="click_token"' not in h
    r = AA.resend(sid)
    assert not r["changed"] and r["sent"] == 0 and "Nothing to resend" in r["message"]
    db.get_db().students.update_one({"_id": sid}, {"$set": {"onboarding_completed_at": timeutil.now()}})
    assert not AA.resend(sid)["changed"] and not [x for x in rows(sid) if ":manual:" in x["idempotency_key"]]


def test_double_submit_sends_once_and_new_render_sends_again(client):
    sid = enroll(); drain()
    h = page(client, sid); tok = token_of(h)
    assert "flash=resent" in post(client, sid, "resend", click_token=tok).headers["location"]
    r2 = post(client, sid, "resend", click_token=tok)
    assert "flash=already" in r2.headers["location"]
    assert len([x for x in rows(sid) if ":manual:" in x["idempotency_key"]]) == 2
    assert "Already resent" in client.get(r2.headers["location"]).text
    tok2 = token_of(page(client, sid))
    assert tok2 != tok and "flash=resent" in post(client, sid, "resend", click_token=tok2).headers["location"]
    assert len([x for x in rows(sid) if ":manual:" in x["idempotency_key"]]) == 4


def test_resend_works_while_paused_and_leaves_counters_untouched(client):
    set_now(ist(10))
    sid = enroll(); drain()
    set_now(ist(15)); drain(); drain()
    db.get_db().students.update_one({"_id": sid}, {"$set": {"escalations": {"form": {"at": timeutil.now(), "reminders_sent": 1}}}})
    AA.pause(sid)
    before = {k: stu(sid).get(k) for k in ("form_reminders_sent", "escalations", "form_reminders_last_at")}
    jobs_before = db.get_db().jobs.count_documents({"type": "form_reminder"})
    r = AA.resend(sid, "tok-cccccccc"); drain()
    assert r["changed"] and stu(sid)["paused"] is True                          # still paused
    assert {k: stu(sid).get(k) for k in before} == before and db.get_db().jobs.count_documents({"type": "form_reminder"}) == jobs_before
    assert any(x["status"] == "delivered" for x in rows(sid, "onboard-link:" + str(sid) + ":manual"))


def test_resend_goes_out_in_quiet_hours_immediately(client):
    set_now(ist(23))
    sid = enroll(); drain()
    AA.resend(sid, "tok-dddddddd")
    drain()
    assert all(x["status"] == "delivered" for x in rows(sid, "onboard-link:" + str(sid) + ":manual"))


def test_resend_failure_modes(client):
    no_contact = db.get_db().students.insert_one({"student_name": "N", "parent_name": "P", "created_at": timeutil.now(), "link_sent_at": timeutil.now()}).inserted_id
    with pytest.raises(AA.ActionError):
        AA.resend(no_contact)
    assert "flash=error" in post(client, no_contact, "resend", click_token="tok-eeeeeeee").headers["location"]
    assert client.post(f"/admin/api/students/{no_contact}/resend", headers=HA).status_code == 422
    assert not db.get_db().admin_actions.count_documents({"student_id": no_contact})                     # the claim was released
    sid = enroll(); drain()
    assert "flash=error" in post(client, sid, "resend").headers["location"]                                  # no token
    assert "flash=error" in post(client, sid, "resend", click_token="bad token!").headers["location"]
    assert not [x for x in rows(sid) if ":manual:" in x["idempotency_key"]]


# ---------- display + log ----------
def test_page_shows_buttons_badges_flash_and_admin_actions_in_ist(client):
    set_now(ist(10))
    sid = enroll(); drain()
    h = page(client, sid)
    assert "Pause automation" in h and "Resume automation" not in h and "No admin actions yet" in h
    p = client.get(post(client, sid, "pause").headers["location"]).text
    assert "Resume automation" in p and "Pause automation" not in p and "<strong>Paused</strong> since 2026-12-14 10:" in p 
    assert "Nothing changed" in client.get(post(client, sid, "pause").headers["location"]).text
    p = client.get(post(client, sid, "resume").headers["location"]).text
    assert "Pause automation" in p and "Resumed: the next reminder" in p
    assert "2026-12-14 10:" in p and ">pause<" in p and ">resume<" in p and "next reminder: form at" in p
    assert client.get(f"/admin/students/{sid}?flash=<script>&n=zz").status_code == 200 and "<script>" not in client.get(f"/admin/students/{sid}?flash=<script>").text


def test_json_twins(client):
    sid = enroll(); drain()
    r = client.post(f"/admin/api/students/{sid}/pause", headers=HA).json()
    assert r["changed"] and r["paused"] and not client.post(f"/admin/api/students/{sid}/pause", headers=HA).json()["changed"]
    assert client.post(f"/admin/api/students/{sid}/resume", headers=HA).json()["changed"]
    r = client.post(f"/admin/api/students/{sid}/resend", headers=HA, json={"click_token": "tok-ffffffff"}).json()
    assert r["changed"] and r["sent"] == 2
    assert not client.post(f"/admin/api/students/{sid}/resend", headers=HA, json={"click_token": "tok-ffffffff"}).json()["changed"]
    assert client.post(f"/admin/api/students/{sid}/resend", headers=HA, json={"click_token": 5}).status_code == 422
    d = client.get(f"/admin/api/students/{sid}/notifications", headers=HA).json()
    assert [a["action"] for a in d["actions"]] == ["resend", "resume", "pause"] and d["student"]["resend"]["step"] == "link" and all(a["at_ist"].endswith("IST") for a in d["actions"])
    assert sum(1 for n in d["notifications"] if n["manual"]) == 2


def test_unknown_malformed_and_cross_student(client):
    for bad in (str(ObjectId()), "nope"):
        for act in ("pause", "resume", "resend"):
            assert client.post(f"/admin/students/{bad}/{act}", data={"click_token": "tok-gggggggg"}).status_code == 404
            assert client.post(f"/admin/api/students/{bad}/{act}", headers=HA).status_code == 404
    a, b = enroll(1), enroll(2); drain()
    AA.pause(a); AA.resend(a, "tok-hhhhhhhh")
    assert stu(b).get("paused") is not True and not [x for x in rows(b) if ":manual:" in x["idempotency_key"]] and AA.list_actions(b) == []
    assert "tok-hhhhhhhh" not in page(client, b) and "paused" not in page(client, b).split("<h3>Notification history")[0].replace("Pause automation", "").lower().replace("unpaused", "")


def test_autoescape_in_action_detail(client):
    sid = enroll(); drain()
    db.get_db().admin_actions.insert_one({"student_id": sid, "action": "pause", "detail": "<script>alert(1)</script>", "at": timeutil.now()})
    h = page(client, sid)
    assert "<script>alert(1)</script>" not in h and "&lt;script&gt;" in h


def test_auth(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        sid = enroll(); db.get_db()   # same test DB
        for act in ("pause", "resume", "resend"):
            assert c.post(f"/admin/students/{sid}/{act}", follow_redirects=False).status_code == 401
            assert c.post(f"/admin/api/students/{sid}/{act}").status_code == 401
            assert c.post(f"/admin/api/students/{sid}/{act}", headers={"X-App-Secret": "dev_app_secret"}).status_code == 401
        assert stu(sid).get("paused") is not True
        assert c.post(f"/admin/students/{sid}/pause", headers=HA, follow_redirects=False).status_code == 303 and stu(sid)["paused"]
        assert c.get(f"/admin/students/{sid}", follow_redirects=False).status_code == 303
