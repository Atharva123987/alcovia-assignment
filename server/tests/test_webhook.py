import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import payments
from app.services.payments import build_payload, sign

SECRET = "whsec_test"
ADMIN = {"X-Admin-Password": "pw"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", SECRET)
    with TestClient(app) as c:
        yield c


def payload(pid="pay_1", **over):
    kw = dict(parent_name="Meera", parent_phone="+919811112345", parent_email="meera@example.com", student_name="Riya", student_phone="+919822223456")
    return build_payload(pid, **{**kw, **over})


def post(client, raw, sig="auto"):
    headers = {"content-type": "application/json"}
    if sig == "auto":
        sig = sign(raw, SECRET)
    if sig is not None:
        headers["X-Razorpay-Signature"] = sig.encode("latin-1")  # raw header bytes, as on the wire
    return client.post("/webhooks/payment", content=raw, headers=headers)


def counts(db):
    return db.students.count_documents({}), db.trigger_events.count_documents({}), db.jobs.count_documents({"type": "send_onboarding_link"})


def test_valid_signed_payload_creates_student_and_pending_job(client):
    from app import db

    r = post(client, payload())
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["duplicate"] is False
    d = db.get_db()
    assert counts(d) == (1, 1, 1)
    s = d.students.find_one({})
    assert (s["source"], s["event_key"], s["parent_name"], s["parent_phone"], s["parent_email"], s["student_name"]) == ("razorpay", "pay_1", "Meera", "+919811112345", "meera@example.com", "Riya")
    job = d.jobs.find_one({"type": "send_onboarding_link"})
    assert job["status"] == "pending" and job["payload"] == {"student_id": str(s["_id"])}
    assert r.json()["student_id"] == str(s["_id"])


def test_replaying_the_same_payload_three_times_leaves_one_student(client):
    from app import db

    raw = payload()
    rs = [post(client, raw) for _ in range(3)]
    assert [r.status_code for r in rs] == [200, 200, 200]
    assert [r.json()["duplicate"] for r in rs] == [False, True, True]
    assert len({r.json()["student_id"] for r in rs}) == 1 and counts(db.get_db()) == (1, 1, 1)


def test_different_payment_id_is_a_new_student(client):
    from app import db

    post(client, payload("pay_1"))
    post(client, payload("pay_2"))
    assert counts(db.get_db()) == (2, 2, 2)


@pytest.mark.parametrize("sig", [None, "", "   ", "deadbeef", "sha256=" + "0" * 64, "é" * 10])
def test_bad_or_missing_signature_is_401_and_creates_nothing(client, sig):
    from app import db

    assert post(client, payload(), sig=sig).status_code == 401
    assert counts(db.get_db()) == (0, 0, 0)


def test_signature_with_wrong_secret_is_401(client):
    from app import db

    assert post(client, payload(), sig=sign(payload(), "other-secret")).status_code == 401
    assert counts(db.get_db()) == (0, 0, 0)


def test_tampered_body_is_401(client):
    from app import db

    raw = payload()
    sig = sign(raw, SECRET)
    assert post(client, raw.replace(b"Riya", b"Rohan"), sig=sig).status_code == 401
    assert counts(db.get_db()) == (0, 0, 0)


def test_signature_is_checked_on_raw_bytes_not_reserialised_json(client):
    from app import db

    raw = payload()
    reserialised = json.dumps(json.loads(raw), indent=2).encode()  # same JSON, different bytes
    assert post(client, reserialised, sig=sign(raw, SECRET)).status_code == 401
    assert post(client, reserialised).status_code == 200  # signed over its own bytes -> fine
    assert counts(db.get_db())[0] == 1


def test_auth_is_checked_before_parsing(client):
    assert post(client, b"not json at all", sig="bad").status_code == 401


def test_verify_uses_constant_time_compare(monkeypatch):
    calls = []
    real = payments.hmac.compare_digest
    monkeypatch.setattr(payments.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    payments.verify(b"x", sign(b"x", SECRET), SECRET)
    assert calls


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        b"[]",
        b'"str"',
        b"{}",
        b'{"event": "payment.captured"}',
        b'{"event": 5, "payload": {"payment": {"entity": {}}}}',
        b'{"event": "payment.captured", "payload": {"payment": {"entity": "x"}}}',
    ],
)
def test_malformed_signed_payload_is_400_and_logged(client, caplog, raw):
    from app import db

    with caplog.at_level(logging.WARNING, logger="webhook"):
        r = post(client, raw)
    assert r.status_code == 400 and r.json()["error"] == "malformed payload"
    assert any("malformed" in m for m in caplog.messages) and counts(db.get_db()) == (0, 0, 0)


def test_missing_payment_id_is_400(client):
    raw = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {"notes": {"parent_phone": "+919811112345", "parent_name": "M", "student_name": "R"}}}}}).encode()
    r = post(client, raw)
    assert r.status_code == 400 and "payment id" in r.json()["error"]


def test_missing_parent_contact_is_400_with_clear_message(client, caplog):
    from app import db

    with caplog.at_level(logging.WARNING, logger="webhook"):
        r = post(client, payload(parent_phone="", parent_email=""))
    assert r.status_code == 400 and "Parent phone or email" in r.json()["error"]
    assert counts(db.get_db()) == (0, 0, 0) and any("rejected" in m for m in caplog.messages)


def test_missing_student_name_is_400(client):
    assert post(client, payload(student_name="")).status_code == 400


def test_contact_falls_back_to_razorpay_entity_email_and_contact(client):
    from app import db

    raw = json.dumps(
        {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_f", "email": "fallback@example.com", "contact": "+919833334444", "notes": {"parent_name": "M", "student_name": "R"}}}},
        }
    ).encode()
    assert post(client, raw).status_code == 200
    s = db.get_db().students.find_one({})
    assert (s["parent_email"], s["parent_phone"]) == ("fallback@example.com", "+919833334444")


@pytest.mark.parametrize("event", ["payment.failed", "refund.processed", "order.paid"])
def test_other_events_are_ignored_with_200(client, event):
    from app import db

    raw = json.dumps({"event": event, "payload": {"payment": {"entity": {"id": "pay_x"}}}}).encode()
    r = post(client, raw)
    assert r.status_code == 200 and r.json() == {"ignored": event} and counts(db.get_db()) == (0, 0, 0)


def test_webhook_secret_defaults_when_env_missing(monkeypatch):
    from app.core.config import webhook_secret

    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET", raising=False)
    assert webhook_secret() == "dev_webhook_secret"


# ---- dev simulator ----
def test_simulate_payment_requires_admin(client):
    assert client.post("/admin/dev/simulate-payment").status_code == 401
    assert client.post("/admin/dev/simulate-payment", headers={"X-Admin-Password": "x"}).status_code == 401


def test_simulate_payment_creates_student_via_same_path_and_replays_idempotently(client):
    from app import db

    r = client.post("/admin/dev/simulate-payment", headers=ADMIN)
    out = r.json()
    assert r.status_code == 200 and out["webhook_status"] == 200 and out["result"]["duplicate"] is False
    assert payments.verify(out["payload"].encode(), out["signature"], SECRET)  # genuinely signed
    pid = json.loads(out["payload"])["payload"]["payment"]["entity"]["id"]
    again = client.post("/admin/dev/simulate-payment", headers=ADMIN, json={"payment_id": pid}).json()
    assert again["result"]["duplicate"] is True and counts(db.get_db()) == (1, 1, 1)
    # the simulated payload also works when POSTed to the real webhook endpoint
    assert post(client, out["payload"].encode(), sig=out["signature"]).json()["duplicate"] is True


def test_simulate_with_invalid_contact_reports_400(client):
    out = client.post("/admin/dev/simulate-payment", headers=ADMIN, json={"parent_phone": "", "parent_email": ""}).json()
    assert out["webhook_status"] == 400
