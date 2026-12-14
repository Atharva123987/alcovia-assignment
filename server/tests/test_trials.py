import re
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import security
from app.main import app
from app.services.enrollment import enroll_student

GOOD = {"parent_name": "Meera Shah", "parent_phone": "+91 98111-12345", "parent_email": "Meera@Example.com",
        "student_name": "Riya Shah", "student_phone": "+919822223456"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture()
def admin(client):
    r = client.post("/admin/login", content=urlencode({"password": "pw"}), headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303
    return client


def get_token(c):
    html = c.get("/admin/trials/new").text
    return re.search(r'name="token" value="([^"]+)"', html).group(1)


def submit(c, token, **over):
    return c.post("/admin/trials", content=urlencode({"token": token, **{**GOOD, **over}}), headers={"content-type": "application/x-www-form-urlencoded"})


def counts():
    d = db.get_db()
    return d.students.count_documents({}), d.trigger_events.count_documents({}), d.jobs.count_documents({"type": "send_onboarding_link"})


# ---------- auth ----------
def test_unauthenticated_access_is_refused(client):
    r = client.get("/admin/trials/new")
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    assert client.post("/admin/trials", content=urlencode({"token": "abcdefgh12", **GOOD})).status_code == 401
    assert counts() == (0, 0, 0)


def test_login_wrong_password_is_401_and_sets_no_cookie(client):
    r = client.post("/admin/login", content="password=nope", headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401 and "Wrong password" in r.text and "set-cookie" not in r.headers
    assert client.post("/admin/login", content="", headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 401


def test_login_sets_secure_cookie_without_the_password_and_works(client):
    r = client.post("/admin/login", content="password=pw", headers={"content-type": "application/x-www-form-urlencoded"})
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower() and "Path=/admin" in cookie
    assert "pw" not in cookie.split(";")[0].split("=", 1)[1] and r.headers["location"] == "/admin/trials/new"
    assert client.get("/admin/trials/new").status_code == 200


def test_forged_tampered_and_expired_cookies_are_refused(client, monkeypatch):
    for bad in ["x", "9999999999.deadbeef", "", "abc.def", f"{int(security.timeutil.real_now().timestamp()) + 999}.00"]:
        client.cookies.set("admin_session", bad, path="/admin")
        assert client.get("/admin/trials/new").status_code == 303
    client.cookies.clear()
    good = security.issue_session()
    monkeypatch.setenv("ADMIN_PASSWORD", "changed")                   # cookie is bound to the password
    client.cookies.set("admin_session", good, path="/admin")
    assert client.get("/admin/trials/new").status_code == 303
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(security, "SESSION_TTL_SECONDS", -10)         # expired on issue
    expired = security.issue_session()
    client.cookies.set("admin_session", expired, path="/admin")
    assert client.get("/admin/trials/new").status_code == 303


def test_admin_header_also_works_for_pages_and_logout_clears_cookie(client):
    assert client.get("/admin/trials/new", headers={"X-Admin-Password": "pw"}).status_code == 200
    assert client.get("/admin/trials/new", headers={"X-Admin-Password": "bad"}).status_code == 303
    client.post("/admin/login", content="password=pw", headers={"content-type": "application/x-www-form-urlencoded"})
    r = client.post("/admin/logout")
    assert r.status_code == 303 and "admin_session=" in r.headers["set-cookie"]
    client.cookies.clear()
    assert client.get("/admin/trials/new").status_code == 303


# ---------- the form ----------
def test_form_renders_hidden_token_and_a_new_token_each_render(admin):
    t1, t2 = get_token(admin), get_token(admin)
    assert t1 != t2 and len(t1) >= 16
    assert 'name="student_phone"' in admin.get("/admin/trials/new").text


def test_one_submit_creates_one_student_with_trial_source_and_job(admin):
    token = get_token(admin)
    r = submit(admin, token)
    assert r.status_code == 200 and "Trial granted" in r.text and "Riya Shah" in r.text and "/admin/trials/new" in r.text
    assert counts() == (1, 1, 1)
    s = db.get_db().students.find_one({})
    assert (s["source"], s["event_key"], s["parent_phone"], s["parent_email"], s["student_phone"]) == \
        ("trial", f"trial:{token}", "+919811112345", "meera@example.com", "+919822223456")
    assert str(s["_id"]) in r.text
    assert db.get_db().jobs.find_one({"type": "send_onboarding_link"})["status"] == "pending"


def test_double_submit_with_same_token_creates_one_and_shows_already_granted(admin):
    token = get_token(admin)
    a, b, c = submit(admin, token), submit(admin, token), submit(admin, token)
    assert [x.status_code for x in (a, b, c)] == [200, 200, 200]
    assert "Trial granted" in a.text and "Already granted" in b.text and "Already granted" in c.text
    assert counts() == (1, 1, 1)
    sid = re.search(r"<code>(\w+)</code>", a.text).group(1)
    assert sid in b.text and sid in c.text


def test_resubmit_with_edited_values_and_same_token_still_one_student_unchanged(admin):
    token = get_token(admin)
    submit(admin, token)
    r = submit(admin, token, student_name="Changed Name")
    assert "Already granted" in r.text and "Riya Shah" in r.text and counts() == (1, 1, 1)


def test_different_tokens_create_separate_students(admin):
    submit(admin, get_token(admin)); submit(admin, get_token(admin))
    assert counts() == (2, 2, 2)


def test_student_phone_is_optional(admin):
    assert submit(admin, get_token(admin), student_phone="").status_code == 200
    assert db.get_db().students.find_one({})["student_phone"] is None


def test_parent_phone_only_or_email_only_is_fine(admin):
    assert submit(admin, get_token(admin), parent_email="").status_code == 200
    assert submit(admin, get_token(admin), parent_phone="", parent_email="a@b.com").status_code == 200
    assert counts()[0] == 2


@pytest.mark.parametrize("over,field,msg", [
    ({"parent_phone": "12345"}, "parent_phone", "Phone looks invalid"),
    ({"parent_phone": "call me"}, "parent_phone", "Phone looks invalid"),
    ({"parent_email": "not-an-email"}, "parent_email", "Email looks invalid"),
    ({"student_phone": "123"}, "student_phone", "Phone looks invalid"),
    ({"parent_name": " "}, "parent_name", "Parent name is required"),
    ({"student_name": ""}, "student_name", "Student name is required"),
    ({"parent_phone": "", "parent_email": ""}, "parent_phone", "at least one"),
])
def test_invalid_input_shows_inline_error_keeps_values_and_creates_nothing(admin, over, field, msg):
    token = get_token(admin)
    r = submit(admin, token, **over)
    assert r.status_code == 400 and msg in r.text
    for k, v in {**GOOD, **over}.items():
        if v.strip():
            assert f'value="{v.strip()}"' in r.text                 # entered values are kept
    assert f'name="token" value="{token}"' in r.text                # same attempt token is kept
    assert counts() == (0, 0, 0)


def test_fixing_the_error_and_resubmitting_with_same_token_creates_one(admin):
    token = get_token(admin)
    assert submit(admin, token, parent_phone="12").status_code == 400
    assert submit(admin, token).status_code == 200 and counts() == (1, 1, 1)


@pytest.mark.parametrize("token", ["", "short", "has spaces here!", "x" * 65, "<script>"])
def test_bad_token_is_rejected_without_creating_anything(admin, token):
    r = submit(admin, token)
    assert r.status_code == 400 and "expired or is invalid" in r.text and counts() == (0, 0, 0)


def test_user_input_is_html_escaped(admin):
    r = submit(admin, get_token(admin), student_name="<b>x</b>")
    assert "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text
    bad = submit(admin, get_token(admin), parent_email='"><script>alert(1)</script>')
    assert "<script>alert(1)</script>" not in bad.text


def test_trial_and_paid_students_have_identical_downstream_rows_apart_from_source(admin):
    submit(admin, get_token(admin), parent_phone="+919811112345", parent_email="meera@example.com", student_phone="+919822223456")
    enroll_student("razorpay", "pay_1", {"name": "Meera Shah", "phone": "+919811112345", "email": "meera@example.com"},
                   {"name": "Riya Shah", "phone": "+919822223456"})
    d = db.get_db()
    t, p = d.students.find_one({"source": "trial"}), d.students.find_one({"source": "razorpay"})
    skip = {"_id", "event_key", "source", "cro_id", "created_at"}
    assert {k: v for k, v in t.items() if k not in skip} == {k: v for k, v in p.items() if k not in skip}
    jt, jp = (d.jobs.find_one({"dedupe_key": f"send_onboarding_link:{x['_id']}"}) for x in (t, p))
    drop = {"_id", "dedupe_key", "payload", "run_at", "created_at"}
    assert {k: v for k, v in jt.items() if k not in drop} == {k: v for k, v in jp.items() if k not in drop}


def test_existing_header_api_still_works_and_cookie_does_not_unlock_it(admin):
    assert admin.get("/admin/clock", headers={"X-Admin-Password": "pw"}).status_code == 200
    assert admin.get("/admin/clock").status_code == 401          # cookie alone doesn't authorise the JSON API
