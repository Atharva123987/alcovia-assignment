"""END-TO-END: the whole assignment flow through the real HTTP layer, real Mongo (throwaway DB), the real worker (`tick()`),
the fast-forward clock (admin endpoint) and NO sleeps. Read it top to bottom: every STEP says what is being proven.

Time model. The app clock is `real now + stored offset`. `Env.advance_to(dt)` moves it EVENT BY EVENT: it jumps to the next due
job (+1 s), ticks the worker, repeats. So a job always runs within a second of its due time and the quiet-hours check at the end
looks at honest send times. Everything is dated far in the future (2027) so the clock only ever moves forward from real time.
The process TZ is forced to America/Los_Angeles by conftest (Windows ignores TZ; the aware-datetime assertions still hold).

Quiet-hours exemption (decided in tasks 10 and 16): the FIRST messages (onboarding link + CRO notice, APK link) and an admin's
manual resend go out immediately, whatever the hour. Every other message must be sent between 08:00 and 20:00 IST."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.core.timeutil import IST
from app.main import app
from app.services import payments, stage as stage_svc, study_nudge
from app.services.notify import attention_items, notify
from app.services.quiet_hours import is_quiet
from app.workers import queue, worker

HA = {"X-Admin-Password": "pw"}
AH = {"X-App-Secret": "dev_app_secret"}
EXEMPT_PREFIXES = ("onboard-link:", "app-link:")        # immediate first messages (tasks 10/16); manual resends are exempt via ":manual:"
D0 = datetime(2027, 3, 1, tzinfo=IST)                    # day 1 of the story


def at(day: int, h: int, m: int = 0) -> datetime:
    return D0.replace(day=D0.day + day - 1, hour=h, minute=m)


class Env:
    """One 'running server': a TestClient (= app lifespan: init_db + seed) over the throwaway DB. restart() = a brand new one."""

    def __init__(self):
        self.client = None
        self.start()

    def start(self):
        self.client = TestClient(app)
        self.client.__enter__()                          # lifespan startup: connects, indexes, seed (worker loop disabled: we tick by hand)
        self.client.post("/admin/login", data={"password": "pw"})

    def stop(self):
        self.client.__exit__(None, None, None)           # lifespan shutdown: db.close()

    def restart(self):
        """Dispose the app and bring up a fresh one over the SAME database: nothing may be lost or duplicated."""
        self.stop()
        self.start()

    # ---- clock ----
    def now(self) -> datetime:
        return datetime.fromisoformat(self.client.get("/admin/clock", headers=HA).json()["now_utc"])

    def advance(self, delta: timedelta):
        assert delta.total_seconds() > 0
        assert self.client.post("/admin/clock/advance", headers=HA, json={"hours": delta.total_seconds() / 3600}).status_code == 200

    def go_to(self, target: datetime):
        """Set the app clock to `target` (IST) from real time: reset, then one advance."""
        self.client.post("/admin/clock/reset", headers=HA)
        self.advance(target - timeutil.real_now())

    def tick(self):
        for _ in range(40):
            if worker.tick() == 0:
                return

    def advance_to(self, target: datetime):
        """Event-driven fast-forward: run every job exactly when it becomes due, then land on `target`."""
        for _ in range(2000):
            self.tick()
            nxt = db.get_db().jobs.find_one({"status": "pending"}, sort=[("run_at", 1)])
            now = self.now()
            stop = target if nxt is None or nxt["run_at"] > target else nxt["run_at"] + timedelta(seconds=1)
            if stop <= now:
                if stop >= target:
                    break
                continue
            self.advance(stop - now)
            if stop >= target:
                self.tick()
                break
        assert self.now() >= target - timedelta(seconds=1)

    # ---- api helpers ----
    def webhook(self, payment_id: str, **notes):
        raw = payments.build_payload(payment_id, parent_name=notes.get("parent_name", "Meera Sharma"), parent_phone=notes.get("parent_phone", "+919811112345"),
                                     parent_email=notes.get("parent_email", "meera@example.com"), student_name=notes.get("student_name", "Riya"), student_phone=notes.get("student_phone", ""))
        return self.client.post("/webhooks/payment", content=raw, headers={"X-Razorpay-Signature": payments.sign(raw)})

    def api(self, path: str):
        r = self.client.get(path, headers=HA)
        assert r.status_code == 200, (path, r.text)
        return r.json()


def rows(sid, prefix=""):
    return list(db.get_db().notifications.find({"student_id": sid, "idempotency_key": {"$regex": f"^{re.escape(prefix)}"}}).sort([("created_at", 1), ("_id", 1)]))


def student(sid):
    return db.get_db().students.find_one({"_id": sid})


def check_stage(env, sid, expected):
    """STEP 8 helper: the stage is DERIVED. The service, the admin JSON and the admin page must all agree with reality."""
    s = student(sid)
    assert "stage" not in s and "stage_name" not in s                                  # never stored
    assert stage_svc.get_stage(s).stage == expected
    row = next(r for r in env.api("/admin/api/students/stages")["students"] if r["student_id"] == str(sid))
    assert row["stage"] == expected
    assert f"<strong>{expected}</strong>" in env.client.get(f"/admin/students/{sid}").text


def snapshot():
    d = db.get_db()
    return {"notifications": d.notifications.count_documents({}), "students": d.students.count_documents({}), "jobs": d.jobs.count_documents({}),
            "keys": sorted(n["idempotency_key"] for n in d.notifications.find({}, {"idempotency_key": 1}))}


@pytest.fixture()
def env(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")           # STEP 7: LLM unconfigured -> plain question text (fallback path)
    e = Env()
    yield e
    e.stop()


def test_whole_assignment_flow(env):
    c = env.client
    # ------------------------------------------------------------------ STEP 1: payment webhook, duplicates
    env.go_to(at(1, 14, 0))                                            # 14:00 IST: reminder 1 will be due 18:00, reminder 2 at 22:00 (quiet)
    bad = c.post("/webhooks/payment", content=b"{}", headers={"X-Razorpay-Signature": "nope"})
    assert bad.status_code == 401 and db.get_db().students.count_documents({}) == 0     # unsigned/forged webhooks create nothing
    results = [env.webhook("pay_e2e_0001", student_phone="+919822223456") for _ in range(3)]     # the SAME payment delivered 3 times
    assert [r.status_code for r in results] == [200, 200, 200]
    assert [r.json()["duplicate"] for r in results] == [False, True, True]
    sid = ObjectId(results[0].json()["student_id"])
    assert db.get_db().students.count_documents({}) == 1 and db.get_db().trigger_events.count_documents({}) == 1
    check_stage(env, sid, "Triggered")

    # ------------------------------------------------------------------ STEP 2: link to the parent + CRO notice, immediately
    env.tick()
    first = [r["idempotency_key"] for r in rows(sid)]
    assert sorted(k.split(":", 2)[2] for k in first) == ["cro", "parent:email", "parent:phone"] and len(first) == 3        # ONE message set despite 3 webhooks
    assert all(r["status"] == "delivered" for r in rows(sid))
    link_body = rows(sid, "onboard-link:")[0]["body"]
    assert "https://app.alcovia.test/onboard/" in link_body
    form_url = "/onboard/" + link_body.split("/onboard/")[1].split()[0].rstrip(".,)")
    assert c.get(form_url).status_code == 200                           # the link opens (and shows only this student)
    assert student(sid)["link_sent_at"] and student(sid).get("form_completed_at") is None
    check_stage(env, sid, "Link sent")

    # ------------------------------------------------------------------ STEP 3: quiet hours. R1 at 18:00 is sent; R2 (22:00) is pushed to 08:00
    env.advance_to(at(1, 18, 5))
    assert [r["idempotency_key"].split(":")[2] for r in rows(sid, "form-reminder:")] == ["1"] * 3 and student(sid)["form_reminders_sent"] == 1
    r1_at = rows(sid, "form-reminder:")[0]["created_at"].astimezone(IST)
    assert (r1_at.hour, r1_at.day) == (18, at(1, 0).day)
    env.advance_to(at(1, 23, 0))                                         # through the evening: R2 was due 22:00 -> must NOT be sent
    assert student(sid)["form_reminders_sent"] == 1 and len(rows(sid, "form-reminder:")) == 3
    job2 = db.get_db().jobs.find_one({"dedupe_key": f"form_reminder:{sid}:2"})
    assert job2["status"] == "pending" and job2["run_at"].astimezone(IST) == at(2, 8, 0)             # pushed to 08:00, never skipped

    # ------------------------------------------------------------------ STEP 4: RESTART mid-flight (+ a crash mid-job)
    before = snapshot()
    env.restart()                                                        # new app + db connection over the same database
    after = snapshot()
    assert after == before                                                # nothing lost, nothing duplicated by startup/seed
    assert db.get_db().jobs.count_documents({"dedupe_key": f"form_reminder:{sid}:2", "status": "pending"}) == 1
    env.advance(at(2, 8, 0) + timedelta(seconds=30) - env.now())          # 08:00:30: reminder 2 is due
    job = queue.claim_one("crashing-worker")                              # a worker takes it ... and dies before finishing (lease stays 'running')
    assert job["dedupe_key"] == f"form_reminder:{sid}:2" and job["status"] == "running"
    worker.tick()
    assert student(sid)["form_reminders_sent"] == 1                       # its lease is still valid: nobody else runs it
    db.get_db().jobs.update_one({"_id": job["_id"]}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})   # the lease expires
    env.tick()                                                            # recovered and run by the next worker: exactly once
    assert student(sid)["form_reminders_sent"] == 2
    r2 = rows(sid, "form-reminder:" + str(sid) + ":2")
    assert len(r2) == 3 and all(x["created_at"].astimezone(IST) >= at(2, 8, 0) for x in r2) and r2[0]["created_at"].astimezone(IST) < at(2, 8, 5)
    env.tick(); env.tick()
    assert len(rows(sid, "form-reminder:")) == 6                          # no extra copy after more ticks

    # ------------------------------------------------------------------ STEP 5: parent submits the form -> APK link now, form reminders stop
    env.advance_to(at(2, 9, 0))
    sent_before = len(rows(sid))
    done = c.post(form_url, data={"parent_name": "Meera Sharma", "student_name": "Riya", "student_phone": "+919822223456"})
    assert done.status_code == 200
    env.tick()
    apk = rows(sid, "app-link:")
    assert sorted(x["idempotency_key"].rsplit(":", 1)[1] for x in apk) == ["cro", "parent", "student"] and all("alcovia.example/app.apk" in x["body"] for x in apk if x["recipient_role"] != "cro")
    assert next(x for x in apk if x["recipient_role"] == "student")["channels"][0]["to"] == "+919822223456"
    assert len(rows(sid)) == sent_before + 3
    check_stage(env, sid, "App link sent")
    env.advance_to(at(2, 12, 30))                                         # R3 would have been due 12:00: the form is done, so nothing
    assert student(sid)["form_reminders_sent"] == 2 and len(rows(sid, "form-reminder:")) == 6

    # ------------------------------------------------------------------ STEP 6: install reminders, then the first login stops them
    env.advance_to(at(2, 13, 5))
    inst = rows(sid, "install-reminder:")
    assert sorted(x["idempotency_key"].rsplit(":", 1)[1] for x in inst) == ["cro", "email", "phone", "student"] and student(sid)["install_reminders_sent"] == 1
    login = c.post("/api/app/first-login", headers=AH, json={"student_id": str(sid)})
    assert login.status_code == 200 and login.json() == {"first_login": True, "onboarding_required": True}
    check_stage(env, sid, "Installed and logged in")
    env.advance_to(at(2, 17, 30))                                         # R2 of install was due 17:00: stopped by the login
    assert student(sid)["install_reminders_sent"] == 1 and len(rows(sid, "install-reminder:")) == 4

    # ------------------------------------------------------------------ STEP 7: adaptive Q&A through the student API; "no exam" -> no exam questions
    asked = []
    for _ in range(20):
        view = c.get("/api/app/onboarding/next", headers=AH, params={"student_id": str(sid)}).json()
        if view["done"]:
            break
        q = view["question"]
        assert q["phrased"] is False and q["text"] == q["original_text"]              # no LLM key: the stored text is used unchanged
        asked.append(q["key"])
        value = "no" if q["key"] == "exam_prep" else ([q["options"][0]["value"]] if q["type"] == "multi_choice" else q["options"][0]["value"] if q["type"] == "single_choice" else "nothing more")
        r = c.post("/api/app/onboarding/answer", headers=AH, json={"student_id": str(sid), "question_key": q["key"], "value": value})
        assert r.status_code == 200, r.text
    assert view["done"] and view["onboarded"] and "exam_prep" in asked and not ({"exam_which", "exam_hours"} & set(asked)) and "study_goal" in asked
    check_stage(env, sid, "Onboarded")
    onboarded_at = student(sid)["onboarding_completed_at"]

    # ------------------------------------------------------------------ STEP 12: study-log nudge for the onboarded student
    study_nudge.ensure_daily_job()
    env.advance_to(at(2, 19, 30))                                        # onboarded 17:30 day 2: the 18:00 check finds no log -> student, then parent 1h later
    nudges = rows(sid, "study-nudge:")
    assert [n["recipient_role"] for n in nudges] == ["student", "parent"] and all(n["status"] == "delivered" for n in nudges)
    assert nudges[0]["created_at"].astimezone(IST).hour == 18 and nudges[1]["created_at"].astimezone(IST).hour == 19
    env.advance_to(at(3, 18, 5))                                         # next day: the student is nudged again; a log now stops the ladder
    assert [n["recipient_role"] for n in rows(sid, "study-nudge:")] == ["student", "parent", "student"]
    assert c.post("/api/app/study-log", headers=AH, json={"student_id": str(sid), "note": "maths"}).json()["logged"] is True
    env.advance_to(at(3, 19, 30))                                        # the parent follow-up (19:05) finds the log and sends nothing
    assert [n["recipient_role"] for n in rows(sid, "study-nudge:")] == ["student", "parent", "student"]
    page = c.get(f"/admin/students/{sid}").text
    assert "last study log: " in page and "(today)" in page

    # ------------------------------------------------------------------ STEP 9: second student, parent phone ends 0000 -> failure visible
    env.advance_to(at(4, 10, 0))
    s2 = ObjectId(env.webhook("pay_e2e_0002", parent_name="Badphone Parent", parent_phone="+919811110000", parent_email="bad@example.com", student_name="Bob").json()["student_id"])
    env.tick()
    phone_row = next(r for r in rows(s2, "onboard-link:") if r["idempotency_key"].endswith("phone"))
    assert phone_row["status"] == "failed" and phone_row["failure_reason"] == "invalid_number"
    assert [(a["channel"], a["status"], a["kind"]) for a in phone_row["attempt_log"]] == [("sms", "failed", "permanent"), ("whatsapp", "failed", "permanent")]
    assert next(r for r in rows(s2, "onboard-link:") if r["idempotency_key"].endswith("email"))["status"] == "delivered"             # email still reaches the parent
    notify(s2, "parent", "demo", "apk_parent", "e2e:fallback-chain")                      # default chain: sms -> whatsapp -> email
    env.tick()
    chain = db.get_db().notifications.find_one({"idempotency_key": "e2e:fallback-chain"})
    assert [a["channel"] for a in chain["attempt_log"]] == ["sms", "whatsapp", "email"] and chain["status"] == "delivered" and chain["channel_used"] == "email"
    att = env.api("/admin/api/attention")
    mine = {(i["problem"]) for i in att["items"] if i["student_id"] == str(s2)}
    assert {"delivery_failed", "contact_problem"} <= mine
    assert "invalid phone number" in next(i for i in att["items"] if i["student_id"] == str(s2) and i["problem"] == "delivery_failed")["detail"]
    hist = env.api(f"/admin/api/students/{s2}/notifications")
    assert any(len(n["attempt_log"]) == 2 and n["status"] == "failed" for n in hist["notifications"]) and "delivery_failed" in hist["student"]["attention"]
    assert f"/admin/students/{s2}" in c.get("/admin/attention").text and f"/admin/students/{s2}" in c.get("/admin/outbox", params={"status": "failed"}).text

    # ------------------------------------------------------------------ STEP 11 (+10 setup): third student: pause / resume / manual resend, then silence
    s3 = ObjectId(env.webhook("pay_e2e_0003", parent_name="Silent Parent", parent_phone="+919833334444", parent_email="silent@example.com", student_name="Sam").json()["student_id"])
    env.tick()
    old_url = "/onboard/" + rows(s3, "onboard-link:")[0]["body"].split("/onboard/")[1].split()[0].rstrip(".,)")
    assert c.get(old_url).status_code == 200
    assert c.post(f"/admin/students/{s3}/pause", follow_redirects=False).status_code == 303 and student(s3)["paused"] is True
    t_pause = env.now()
    env.advance_to(t_pause + timedelta(hours=9))                          # a reminder falls due while paused: nothing is sent
    assert student(s3).get("form_reminders_sent", 0) == 0 and rows(s3, "form-reminder:") == []
    resend_page = c.get(f"/admin/students/{s3}").text
    token = re.search(r'name="click_token" value="([^"]+)"', resend_page).group(1)
    assert c.post(f"/admin/students/{s3}/resend", data={"click_token": token}, follow_redirects=False).status_code == 303      # works even when paused
    assert "already" in c.post(f"/admin/students/{s3}/resend", data={"click_token": token}, follow_redirects=False).headers["location"]
    env.tick()
    manual = [r for r in rows(s3) if ":manual:" in r["idempotency_key"]]
    assert len(manual) == 2 and all(r["manual"] and r["manual_by"] == "admin" and r["status"] == "delivered" for r in manual)
    new_url = "/onboard/" + manual[0]["body"].split("/onboard/")[1].split()[0].rstrip(".,)")
    assert c.get(old_url).status_code == 404 and c.get(new_url).status_code == 200 and student(s3)["paused"] is True
    assert c.post(f"/admin/students/{s3}/resume", follow_redirects=False).status_code == 303 and student(s3)["paused"] is False
    assert "manual resend" in c.get(f"/admin/students/{s3}").text

    # ------------------------------------------------------------------ STEP 10: six unanswered reminders -> exactly ONE CRO escalation
    env.advance_to(env.now() + timedelta(days=4))
    st3 = student(s3)
    assert st3["form_reminders_sent"] == 6 and "form" in st3["escalations"]
    esc = rows(s3, "escalation:")
    assert len(esc) == 1 and esc[0]["recipient_role"] == "cro" and "Please call the parent" in esc[0]["body"]
    assert len(rows(s3, "form-reminder:")) == 6 * 3 and not rows(s3, f"form-reminder:{s3}:7")
    assert any(i["problem"] == "parent_unresponsive" and i["student_id"] == str(s3) for i in env.api("/admin/api/attention")["items"])
    check_stage(env, s3, "Link sent")
    check_stage(env, s2, "Link sent")
    env.advance_to(env.now() + timedelta(days=1))
    assert len(rows(s3, "escalation:")) == 1                              # never repeats

    # ------------------------------------------------------------------ GLOBAL INVARIANTS
    d = db.get_db()
    keys = [n["idempotency_key"] for n in d.notifications.find({}, {"idempotency_key": 1})]
    assert len(keys) == len(set(keys))                                    # no duplicated notification
    assert not list(d.notifications.aggregate([{"$group": {"_id": "$idempotency_key", "n": {"$sum": 1}}}, {"$match": {"n": {"$gt": 1}}}]))
    assert not list(d.jobs.aggregate([{"$group": {"_id": "$dedupe_key", "n": {"$sum": 1}}}, {"$match": {"n": {"$gt": 1}}}]))
    attention_keys = {i.get("idempotency_key") for i in attention_items()}
    failed = [n["idempotency_key"] for n in d.notifications.find({"status": "failed"})]
    assert failed and set(failed) <= attention_keys                       # every failed send is visible in needs-attention
    assert all("stage" not in s for s in d.students.find({}))             # the stage is never stored
    assert d.students.count_documents({}) == 3
    _assert_all_datetimes_aware_utc(d)
    _assert_no_send_in_quiet_hours(d)
    assert onboarded_at.tzinfo is not None and env.now().tzinfo is not None


def _walk(v):
    if isinstance(v, dict):
        for x in v.values():
            yield from _walk(x)
    elif isinstance(v, list):
        for x in v:
            yield from _walk(x)
    else:
        yield v


def _assert_all_datetimes_aware_utc(d):
    """Every datetime in every collection is timezone-aware and UTC (IST is only for display/scheduling maths)."""
    checked = 0
    for name in d.list_collection_names():
        for doc in d[name].find({}):
            for v in _walk(doc):
                if isinstance(v, datetime):
                    assert v.tzinfo is not None and v.utcoffset() == timedelta(0), (name, v)
                    checked += 1
    assert checked > 100


def _assert_no_send_in_quiet_hours(d):
    """Property over the WHOLE run: no delivery attempt of a reminder/nudge/escalation happened between 20:00 and 08:00 IST.
    Exempt: the immediate first messages (onboard-link:, app-link:) and manual admin resends (decided in tasks 10/16/27)."""
    scanned = 0
    for n in d.notifications.find({}):
        key = n["idempotency_key"]
        if key.startswith(EXEMPT_PREFIXES) or ":manual:" in key or key.startswith("e2e:"):
            continue
        for a in n["attempt_log"]:
            assert not is_quiet(a["at"]), f"{key} attempted at {timeutil.fmt_ist(a['at'])}"
            scanned += 1
    assert scanned >= 30
    assert any(n["idempotency_key"].startswith("form-reminder:") and timeutil.to_ist(n["created_at"]).hour == 8 for n in d.notifications.find({}))   # the pushed one did go at 08:xx
