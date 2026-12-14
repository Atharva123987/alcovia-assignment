import re

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import onboarding_link as OL
from app.services.enrollment import LINK_JOB, enroll_student
from app.services.notify import attention_items
from app.workers import queue, worker


class Crash(BaseException):
    """Simulates the process dying (not caught by the worker's `except Exception`)."""


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test")
    with TestClient(app) as c:
        yield c


def enroll(n=1, phone="+919811112345", email="meera@example.com", name="Riya"):
    return enroll_student("trial", f"trial:ol{n}", {"name": "Meera", "phone": phone, "email": email}, {"name": name, "phone": ""}).student["_id"]


def drain():
    for _ in range(10):
        if worker.tick() == 0:
            return


def rows(sid):
    return {r["idempotency_key"].split(":", 2)[2]: r for r in db.get_db().notifications.find({"student_id": sid})}


def url_of(row):
    return re.search(r"https?://\S+/onboard/[A-Za-z0-9_-]+", row["body"]).group(0)


def valid_links(sid):
    return db.get_db().onboarding_links.count_documents({"student_id": sid, "invalidated_at": None})


# ---------- passing criteria ----------
def test_after_enrollment_outbox_has_parent_phone_parent_email_and_cro(client):
    sid = enroll()
    drain()
    r = rows(sid)
    assert set(r) == {"parent:phone", "parent:email", "cro"}
    assert all(x["status"] == "delivered" for x in r.values())
    assert r["parent:phone"]["channels"][0]["to"] == "+919811112345" and [c["channel"] for c in r["parent:phone"]["channels"]] == ["sms", "whatsapp"]
    assert [c["channel"] for c in r["parent:email"]["channels"]] == ["email"]
    assert r["parent:phone"]["recipient_role"] == r["parent:email"]["recipient_role"] == "parent" and r["cro"]["recipient_role"] == "cro"
    assert url_of(r["parent:phone"]) == url_of(r["parent:email"]) and url_of(r["parent:phone"]).startswith("https://app.alcovia.test/onboard/")
    assert "Meera" in r["parent:phone"]["body"] and "Riya" in r["parent:phone"]["body"] and "72h" in r["parent:phone"]["body"]
    assert "/onboard/" not in r["cro"]["body"] and "Riya" in r["cro"]["body"]
    assert db.get_db().jobs.find_one({"type": LINK_JOB})["status"] == "done"
    assert db.get_db().students.find_one({"_id": sid})["link_sent_at"] is not None


def test_link_in_outbox_body_opens_that_students_page(client):
    a, b = enroll(1, name="Alice"), enroll(2, name="Bob")
    drain()
    ra, rb = client.get(url_of(rows(a)["parent:phone"]).replace("https://app.alcovia.test", "")), client.get(url_of(rows(b)["parent:email"]).replace("https://app.alcovia.test", ""))
    assert ra.status_code == rb.status_code == 200
    assert "Alice" in ra.text and "Bob" not in ra.text and "Bob" in rb.text and "Alice" not in rb.text


def test_cro_is_the_assigned_one(client):
    sid = enroll()
    drain()
    cro = db.get_db().cros.find_one({"code": db.get_db().students.find_one({"_id": sid})["cro_id"]})
    assert rows(sid)["cro"]["channels"][0]["to"] == cro["phone"]


def test_simulated_payment_end_to_end(client):
    r = client.post("/admin/dev/simulate-payment", headers={"X-Admin-Password": "pw"})
    assert r.status_code == 200
    drain()
    sid = db.get_db().students.find_one()["_id"]
    assert set(rows(sid)) == {"parent:phone", "parent:email", "cro"}
    assert client.get(url_of(rows(sid)["parent:phone"]).replace("https://app.alcovia.test", "")).status_code == 200


def test_running_the_job_twice_keeps_outbox_and_link_unchanged(client):
    sid = enroll()
    drain()
    before = db.get_db().notifications.count_documents({}), url_of(rows(sid)["parent:phone"]), db.get_db().students.find_one()["link_sent_at"]
    OL.send_onboarding_link(sid)
    db.get_db().jobs.update_one({"type": LINK_JOB}, {"$set": {"status": "pending", "run_at": db.get_db().jobs.find_one()["created_at"]}})  # re-run via the worker too
    drain()
    after = db.get_db().notifications.count_documents({}), url_of(rows(sid)["parent:phone"]), db.get_db().students.find_one()["link_sent_at"]
    assert before == after
    assert db.get_db().onboarding_links.count_documents({}) == 1 and valid_links(sid) == 1
    assert client.get(before[1].replace("https://app.alcovia.test", "")).status_code == 200      # the sent link still works
    assert sum(len(r["attempt_log"]) for r in db.get_db().notifications.find()) == 3             # nothing re-sent


# ---------- crash windows ----------
def test_crash_after_link_issued_before_any_notify(client, monkeypatch):
    sid = enroll()
    def boom(*a, **k):
        raise Crash()
    monkeypatch.setattr(OL, "notify", boom)
    with pytest.raises(Crash):
        OL.send_onboarding_link(sid)
    assert db.get_db().notifications.count_documents({}) == 0 and valid_links(sid) == 1       # orphan link, never sent
    monkeypatch.undo()
    OL.send_onboarding_link(sid)
    drain()
    r = rows(sid)
    assert set(r) == {"parent:phone", "parent:email", "cro"} and valid_links(sid) == 1         # orphan replaced by the sent one
    assert client.get(url_of(r["parent:phone"]).replace("https://app.alcovia.test", "")).status_code == 200


def test_crash_after_first_notify_reuses_the_same_link_and_does_not_resend(client, monkeypatch):
    sid = enroll()
    real, calls = OL.notify, []
    def crash_after_first(*a, **k):
        out = real(*a, **k)
        calls.append(1)
        raise Crash()
    monkeypatch.setattr(OL, "notify", crash_after_first)
    with pytest.raises(Crash):
        OL.send_onboarding_link(sid)
    first_url = url_of(rows(sid)["parent:phone"])
    assert set(rows(sid)) == {"parent:phone"}
    monkeypatch.undo()
    worker.tick()                                   # the first notify delivers (job for it already queued)
    queue.recover_expired_leases()
    db.get_db().jobs.update_one({"type": LINK_JOB}, {"$set": {"status": "pending"}})
    drain()
    r = rows(sid)
    assert set(r) == {"parent:phone", "parent:email", "cro"}
    assert url_of(r["parent:email"]) == first_url and url_of(r["parent:phone"]) == first_url
    assert db.get_db().onboarding_links.count_documents({}) == 1 and valid_links(sid) == 1       # NO second token
    assert len(r["parent:phone"]["attempt_log"]) == 1                                           # SMS sent exactly once
    assert client.get(first_url.replace("https://app.alcovia.test", "")).status_code == 200


def test_worker_crash_mid_job_lease_recovery(client, monkeypatch):
    sid = enroll()
    real, n = OL.notify, []
    def crash_second(*a, **k):
        n.append(1)
        if len(n) == 2:
            raise Crash()
        return real(*a, **k)
    monkeypatch.setattr(OL, "notify", crash_second)
    with pytest.raises(Crash):
        worker.tick()
    monkeypatch.undo()
    db.get_db().jobs.update_one({"type": LINK_JOB}, {"$set": {"lease_until": queue.timeutil.real_now() - queue.timedelta(seconds=1)}})
    drain()
    r = rows(sid)
    assert set(r) == {"parent:phone", "parent:email", "cro"} and valid_links(sid) == 1
    assert url_of(r["parent:phone"]) == url_of(r["parent:email"])
    assert db.get_db().jobs.find_one({"type": LINK_JOB})["status"] == "done"


# ---------- contact problems / independence ----------
def test_invalid_parent_phone_email_still_goes_and_student_needs_attention(client):
    sid = enroll(phone="+919810000000")           # ends in 0000 = invalid number in the mock
    drain()
    r = rows(sid)
    assert r["parent:email"]["status"] == "delivered" and r["cro"]["status"] == "delivered"
    assert r["parent:phone"]["status"] == "failed"
    items = attention_items(sid)
    assert [i["idempotency_key"] for i in items] == [f"onboard-link:{sid}:parent:phone"] and items[0]["problem"] == "delivery_failed"
    assert db.get_db().students.find_one({"_id": sid})["link_sent_at"] is not None


def test_phone_only_parent(client):
    sid = enroll(email="")
    drain()
    assert set(rows(sid)) == {"parent:phone", "cro"}


def test_email_only_parent(client):
    sid = enroll(phone="")
    drain()
    assert set(rows(sid)) == {"parent:email", "cro"}
    assert client.get(url_of(rows(sid)["parent:email"]).replace("https://app.alcovia.test", "")).status_code == 200


def test_cro_delivery_failure_does_not_affect_parent_messages(client):
    sid = enroll()
    cro = db.get_db().students.find_one({"_id": sid})["cro_id"]
    db.get_db().cros.update_one({"code": cro}, {"$set": {"phone": "+919810000000", "email": "x@bounce.test"}})
    drain()
    r = rows(sid)
    assert r["cro"]["status"] == "failed" and r["parent:phone"]["status"] == r["parent:email"]["status"] == "delivered"
    assert any(i["idempotency_key"].endswith(":cro") for i in attention_items(sid))


def test_all_parent_channels_failing_does_not_block_cro(client):
    sid = enroll(phone="+919810000000", email="x@bounce.test")
    drain()
    r = rows(sid)
    assert r["parent:phone"]["status"] == r["parent:email"]["status"] == "failed" and r["cro"]["status"] == "delivered"


def test_one_message_failing_to_queue_does_not_stop_the_others(client, monkeypatch):
    sid = enroll()
    real = OL.notify
    def flaky(student_id, recipient, kind, template, key, **kw):
        if key.endswith("parent:phone"):
            raise RuntimeError("db hiccup")
        return real(student_id, recipient, kind, template, key, **kw)
    monkeypatch.setattr(OL, "notify", flaky)
    with pytest.raises(RuntimeError):
        OL.send_onboarding_link(sid)
    assert set(rows(sid)) == {"parent:email", "cro"}              # the others were queued before the error surfaced
    assert db.get_db().students.find_one({"_id": sid}).get("link_sent_at") is None
    monkeypatch.undo()
    OL.send_onboarding_link(sid)
    drain()
    r = rows(sid)
    assert set(r) == {"parent:phone", "parent:email", "cro"} and url_of(r["parent:phone"]) == url_of(r["parent:email"])
    assert valid_links(sid) == 1


# ---------- failure / misc ----------
def test_unknown_student_fails_clearly(client):
    from bson import ObjectId
    ghost = ObjectId()
    with pytest.raises(LookupError, match="not found"):
        OL.send_onboarding_link(ghost)
    queue.enqueue(LINK_JOB, f"{LINK_JOB}:{ghost}", payload={"student_id": str(ghost)})
    worker.tick()
    j = db.get_db().jobs.find_one({"dedupe_key": f"{LINK_JOB}:{ghost}"})
    assert j["status"] != "done" and "not found" in str(j)
    assert db.get_db().notifications.count_documents({}) == 0 and db.get_db().onboarding_links.count_documents({}) == 0


def test_goes_out_immediately_even_in_quiet_hours(client):
    from app.core import timeutil
    ist = timeutil.to_ist(timeutil.now())
    target = ist.replace(hour=22, minute=0, second=0, microsecond=0)
    timeutil.advance(minutes=int(((target - ist).total_seconds() % 86400) // 60) + 1)    # now ~22:00 IST (quiet hours)
    assert timeutil.to_ist(timeutil.now()).hour == 22
    sid = enroll()
    drain()
    assert {r["status"] for r in rows(sid).values()} == {"delivered"}
