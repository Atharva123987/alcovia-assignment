import base64
import logging
import re
import threading
from datetime import timedelta

import pytest
from bson import json_util
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.main import RedactOnboardTokens, app
from app.services import links
from app.services.links import hash_token, issue_link, mark_used, resolve_link
from app.services.enrollment import enroll_student


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("BASE_URL", "https://app.alcovia.test/")
    with TestClient(app) as c:
        yield c


def mk(n=1, name=None):
    r = enroll_student("trial", f"trial:t{n}-{name}", {"name": f"Parent{name or n}", "phone": "+919811112345", "email": f"p{n}@x.com"}, {"name": name or f"Kid{n}", "phone": ""})
    return r.student["_id"]


def page(c, token):
    return c.get(f"/onboard/{token}")


# ---------- token properties ----------
def test_token_is_32_random_bytes_urlsafe_and_url_uses_base_url(client):
    sid = mk()
    link = issue_link(sid)
    assert len(link.token) == 43 and re.fullmatch(r"[A-Za-z0-9_-]{43}", link.token)
    assert len(base64.urlsafe_b64decode(link.token + "=")) == 32
    assert link.url == f"https://app.alcovia.test/onboard/{link.token}"


def test_tokens_are_unique_across_many_issues(client):
    ids = db.get_db().students.insert_many([{"student_name": f"s{i}", "parent_name": "p"} for i in range(300)]).inserted_ids
    tokens = {issue_link(i).token for i in ids}
    assert len(tokens) == 300
    assert db.get_db().onboarding_links.count_documents({}) == 300


def test_only_hash_is_stored_and_no_plaintext_anywhere_in_db(client):
    sid = mk()
    link = issue_link(sid)
    d = db.get_db()
    doc = d.onboarding_links.find_one({})
    assert doc["token_hash"] == hash_token(link.token) and link.token not in doc.values()
    page(client, link.token)                                        # using the link must not leak it either
    dump = "".join(json_util.dumps(list(d[c].find({}))) for c in d.list_collection_names())
    assert link.token not in dump
    assert doc["used_at"] is None and doc["invalidated_at"] is None and doc["student_id"] == sid


def test_expiry_defaults_to_72h_from_settings_using_the_clock(client):
    timeutil.advance(hours=5)
    sid = mk()
    link = issue_link(sid)
    doc = db.get_db().onboarding_links.find_one({})
    assert doc["expires_at"] - doc["created_at"] == timedelta(hours=72) and link.expires_at == doc["expires_at"]
    assert abs((doc["created_at"] - timeutil.now()).total_seconds()) < 3          # created at fast-forwarded time


def test_expiry_follows_the_link_ttl_setting(client):
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"link_ttl_hours": 24}})
    link = issue_link(mk())
    assert db.get_db().onboarding_links.find_one({})["expires_at"] - db.get_db().onboarding_links.find_one({})["created_at"] == timedelta(hours=24)
    assert link.expires_at


def test_issue_link_for_unknown_student_raises(client):
    from bson import ObjectId
    with pytest.raises(LookupError):
        issue_link(ObjectId())
    assert db.get_db().onboarding_links.count_documents({}) == 0


# ---------- resolving / the public page ----------
def test_valid_token_shows_only_that_students_page_and_never_another(client):
    a, b = mk(1, "Alice"), mk(2, "Bob")
    la, lb = issue_link(a), issue_link(b)
    assert la.token != lb.token
    ra, rb = page(client, la.token), page(client, lb.token)
    assert ra.status_code == rb.status_code == 200
    assert "Alice" in ra.text and "Bob" not in ra.text and "Parent2" not in ra.text
    assert "Bob" in rb.text and "Alice" not in rb.text and "Parent1" not in rb.text
    for secret in ("+919811112345", "p1@x.com", "cro_", "trial:"):                 # nothing beyond the student's names
        assert secret not in ra.text


def test_public_page_needs_no_admin_auth_and_has_privacy_headers(client):
    link = issue_link(mk())
    r = page(client, link.token)                                                    # no admin cookie/header
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    bad = page(client, "x" * 43)
    assert bad.headers["cache-control"] == "no-store" and bad.headers["referrer-policy"] == "no-referrer"


def test_user_data_is_escaped_on_the_page(client):
    sid = db.get_db().students.insert_one({"student_name": "<script>x</script>", "parent_name": "A&B"}).inserted_id
    r = page(client, issue_link(sid).token)
    assert "<script>x</script>" not in r.text and "&lt;script&gt;" in r.text and "A&amp;B" in r.text


def test_resend_invalidates_old_token_and_new_works(client):
    sid = mk()
    old, new = issue_link(sid), issue_link(sid)
    assert old.token != new.token
    assert page(client, old.token).status_code == 404
    assert page(client, new.token).status_code == 200
    d = db.get_db().onboarding_links
    assert d.count_documents({"invalidated_at": None}) == 1 and d.count_documents({}) == 2
    third = issue_link(sid)
    assert page(client, new.token).status_code == 404 and page(client, third.token).status_code == 200


def test_resend_for_one_student_does_not_affect_another(client):
    a, b = mk(1), mk(2)
    la, lb = issue_link(a), issue_link(b)
    issue_link(a)
    assert page(client, la.token).status_code == 404 and page(client, lb.token).status_code == 200


def test_concurrent_resends_leave_exactly_one_valid_link(client):
    sid = mk()
    out = []
    ts = [threading.Thread(target=lambda: out.append(issue_link(sid))) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    valid = [l for l in out if resolve_link(l.token).status == "valid"]
    assert len(valid) == 1 and db.get_db().onboarding_links.count_documents({"invalidated_at": None}) == 1


def test_link_expires_when_clock_advances_past_ttl(client):
    link = issue_link(mk())
    assert page(client, link.token).status_code == 200
    timeutil.advance(hours=71, minutes=59)
    assert page(client, link.token).status_code == 200
    timeutil.advance(minutes=2)
    assert page(client, link.token).status_code == 404


def test_expiry_boundary_is_exclusive(client):
    link = issue_link(mk())
    d = db.get_db().onboarding_links
    d.update_one({}, {"$set": {"expires_at": timeutil.now() + timedelta(seconds=30)}})
    assert resolve_link(link.token).status == "valid"
    d.update_one({}, {"$set": {"expires_at": timeutil.now() - timedelta(milliseconds=1)}})
    assert resolve_link(link.token).status == "invalid"


def test_all_invalid_cases_return_identical_status_and_body_with_no_leak(client):
    sid = mk(1, "Alice")
    expired = issue_link(sid)
    db.get_db().onboarding_links.update_one({}, {"$set": {"expires_at": timeutil.now() - timedelta(hours=1)}})
    replaced = issue_link(sid)                         # also invalidates `expired`, so make a separate expired one
    other = mk(2, "Bob")
    exp2 = issue_link(other)
    db.get_db().onboarding_links.update_one({"student_id": other}, {"$set": {"expires_at": timeutil.now() - timedelta(hours=1)}})
    old = issue_link(mk(3, "Cara")); issue_link(db.get_db().onboarding_links.find_one({"token_hash": hash_token(old.token)})["student_id"])
    orphan_sid = db.get_db().students.insert_one({"student_name": "Ghost", "parent_name": "G"}).inserted_id
    orphan = issue_link(orphan_sid); db.get_db().students.delete_one({"_id": orphan_sid})
    bad_tokens = [expired.token, exp2.token, old.token, orphan.token, "A" * 43, "a", "ü" * 20, "x" * 5000, "..%2f..", "%00", "%20", " ", "null", "undefined",
                  "😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀😀"]
    responses = [page(client, t) for t in bad_tokens] + [client.get("/onboard/"), client.get("/onboard")]
    assert {r.status_code for r in responses} == {404}
    assert len({r.text for r in responses}) == 1                                  # byte-identical bodies
    assert len({(r.headers["cache-control"], r.headers["content-type"]) for r in responses}) == 1
    body = responses[0].text
    assert "Alice" not in body and "Bob" not in body and "not valid" in body and expired.token not in body
    assert page(client, replaced.token).status_code == 200                         # sanity: a real one still works


def test_already_submitted_shows_thank_you_not_the_form(client):
    sid = mk(1, "Alice")
    link = issue_link(sid)
    mark_used(db.get_db().onboarding_links.find_one({})["_id"])
    r = page(client, link.token)
    assert r.status_code == 200 and "Thank you" in r.text and "Alice" in r.text and "form will appear" not in r.text
    first = db.get_db().onboarding_links.find_one({})["used_at"]
    mark_used(db.get_db().onboarding_links.find_one({})["_id"])
    assert db.get_db().onboarding_links.find_one({})["used_at"] == first          # idempotent: first timestamp wins


def test_used_link_that_was_replaced_is_invalid(client):
    sid = mk()
    link = issue_link(sid)
    mark_used(db.get_db().onboarding_links.find_one({})["_id"])
    issue_link(sid)
    assert page(client, link.token).status_code == 404


def test_resolve_does_hash_lookup_and_constant_time_compare(monkeypatch, client):
    calls = []
    real = links.hmac.compare_digest
    monkeypatch.setattr(links.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    link = issue_link(mk())
    assert resolve_link(link.token).status == "valid" and calls


def test_access_log_filter_redacts_onboarding_tokens():
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "GET", "/onboard/SECRETSECRETSECRETSECRETSECRETSECRET123?x=1", "1.1", 200), None)
    assert RedactOnboardTokens().filter(rec) and "SECRET" not in rec.getMessage() and "/onboard/[redacted]" in rec.getMessage()
    other = logging.LogRecord("x", logging.INFO, "", 0, "%s", ("/admin/clock",), None)
    RedactOnboardTokens().filter(other)
    assert other.getMessage() == "/admin/clock"


def test_nothing_in_app_logs_the_token(client, caplog):
    link = issue_link(mk())
    with caplog.at_level(logging.DEBUG):
        page(client, link.token); page(client, "z" * 43)
    app_logs = [r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]  # httpx is the test client, not the app
    assert not any(link.token in m for m in app_logs)
