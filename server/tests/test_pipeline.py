import time
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.collection import Collection

from app import db
from app.core import timeutil
from app.main import app
from app.services import pipeline as P
from app.services import stage as S
from app.services.enrollment import enroll_student
from app.services.escalation import escalate
from app.workers import worker

HA = {"X-Admin-Password": "pw"}
NAMES = P.STAGE_NAMES
FIELDS = [f for _, f in S.STAGES]


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"})
        yield c


def mk(name="Riya", parent="Meera", stage=0, ago_hours=1, **extra):
    """Insert a student whose facts for stages 0..stage are set, the last one `ago_hours` ago."""
    now = timeutil.now()
    d = {"_id": ObjectId(), "student_name": name, "parent_name": parent, "source": "trial", "cro_id": "cro_1"}
    for i in range(stage + 1):
        d[FIELDS[i]] = now - timedelta(hours=ago_hours + (stage - i))
    db.get_db().students.insert_one(d | extra)
    return d["_id"]


def rows(client, **params):
    r = client.get("/admin/api/students/stages", params=params, headers=HA)
    assert r.status_code == 200
    return r.json()


def drain():
    for _ in range(15):
        if worker.tick() == 0:
            return


# ---------- derived data ----------
@pytest.mark.parametrize("i", range(6))
def test_each_stage_matches_get_stage_over_the_facts(client, i):
    sid = mk(stage=i)
    r = rows(client)["students"][0]
    info = S.get_stage(db.get_db().students.find_one({"_id": sid}))
    assert r["stage"] == info.stage == NAMES[i] and r["stage_index"] == i
    assert f"<td>{NAMES[i]}</td>" in client.get("/admin").text


def test_paused_and_inconsistent_cases(client):
    mk(name="P", stage=2, paused=True)
    mk(name="I", stage=0, first_app_login_at=timeutil.now() - timedelta(hours=1))
    by = {r["student_name"]: r for r in rows(client)["students"]}
    assert by["P"]["paused"] and by["P"]["stage"] == "Form completed" and by["I"]["inconsistent"] and by["I"]["stage"] == "Installed and logged in"
    html = client.get("/admin").text
    assert ">paused<" in html and ">inconsistent<" in html


def test_stuck_for_advances_with_the_fast_forward_clock(client):
    timeutil.reset()
    mk(name="A", stage=1, ago_hours=0)
    first = rows(client)["students"][0]["stuck_for_seconds"]
    assert first < 30 and rows(client)["students"][0]["stuck_for"] == "<1m"
    assert client.post("/admin/clock/advance", json={"hours": 5}, headers=HA).status_code == 200
    r = rows(client)["students"][0]
    assert 5 * 3600 <= r["stuck_for_seconds"] < 5 * 3600 + 60 and r["stuck_for"] == "5h 0m" and r["stuck"] is False
    assert "5h 0m" in client.get("/admin").text
    timeutil.reset()


def test_human_duration():
    assert [P.human_duration(s) for s in (0, 59, 60, 3599, 3600, 18720, 86400, 183600)] == ["<1m", "<1m", "1m", "59m", "1h 0m", "5h 12m", "1d 0h", "2d 3h"]
    assert P.human_duration(-5) == "<1m"


def test_onboarded_is_not_stuck_and_greyed(client):
    mk(name="Done", stage=5, ago_hours=500)
    r = rows(client)["students"][0]
    assert r["stuck"] is False and r["stuck_for"] is None
    assert 'color:#999">-<' in client.get("/admin").text


def test_counts_per_stage(client):
    for i in (0, 0, 1, 3, 3, 3, 5):
        mk(stage=i)
    d = rows(client)
    assert d["counts"] == {"Triggered": 2, "Link sent": 1, "Form completed": 0, "App link sent": 3, "Installed and logged in": 0, "Onboarded": 1}
    assert d["total"] == d["total_all"] == 7


def test_reminder_counts_use_the_max_reminders_setting(client):
    mk(name="R", stage=1, form_reminders_sent=2, install_reminders_sent=None)
    r = rows(client)["students"][0]
    assert r["form_reminders"] == "2/6" and r["install_reminders"] == "0/6"
    assert "form 2/6, install 0/6" in client.get("/admin").text
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 9}})
    assert rows(client)["students"][0]["form_reminders"] == "2/9" and "form 2/9" in client.get("/admin").text


def test_cro_source_and_detail_link(client):
    sid = mk(name="C")
    r = rows(client)["students"][0]
    assert r["cro_code"] == "cro_1" and r["cro_name"] == "Asha Verma" and r["source"] == "trial"
    html = client.get("/admin").text
    assert "Asha Verma" in html and f'href="/admin/students/{sid}"' in html


# ---------- attention via the real services ----------
def test_attention_badges_for_failed_send_invalid_phone_and_escalated(client):
    good = enroll_student("trial", "trial:g", {"name": "Pg", "phone": "+919811112345", "email": ""}, {"name": "Good", "phone": ""}).student["_id"]
    bad = enroll_student("trial", "trial:b", {"name": "Pb", "phone": "+919811110000", "email": ""}, {"name": "BadPhone", "phone": ""}).student["_id"]   # 0000 = invalid number
    esc = enroll_student("trial", "trial:e", {"name": "Pe", "phone": "+919811112346", "email": ""}, {"name": "Escalated", "phone": ""}).student["_id"]
    drain()
    assert escalate(esc, "form") == "sent"
    by = {r["student_name"]: r for r in rows(client)["students"]}
    assert by["Good"]["attention"] == [] and "parent_unresponsive" in by["Escalated"]["attention"]
    assert set(by["BadPhone"]["attention"]) & {"contact_problem", "delivery_failed"}
    only = rows(client, attention="1")
    assert {r["student_name"] for r in only["students"]} == {"BadPhone", "Escalated"} and only["total"] == 2
    html = client.get("/admin?attention=1").text
    assert "parent_unresponsive" in html and ("contact_problem" in html or "delivery_failed" in html) and "Good</a>" not in html


# ---------- filters, sorting, paging ----------
def seed_mix():
    mk(name="Alice", parent="Anna", stage=1, ago_hours=30)
    mk(name="Bobby", parent="Bea", stage=1, ago_hours=2)
    mk(name="Cara", parent="Cleo", stage=3, ago_hours=10)
    mk(name="Dan", parent="Dee", stage=5, ago_hours=100)


def names(client, **p):
    return [r["student_name"] for r in rows(client, **p)["students"]]


def test_filters_sorting_and_combinations(client):
    seed_mix()
    assert names(client) == ["Alice", "Cara", "Bobby", "Dan"]                          # stuck longest first, Onboarded last
    assert names(client, stage="Link sent") == ["Alice", "Bobby"]
    assert names(client, stuck="1") == ["Alice"]                                         # > 24h; Dan (100h) is Onboarded so excluded
    assert names(client, q="bo") == ["Bobby"] and names(client, q="CLEO") == ["Cara"]   # case-insensitive, student or parent
    assert names(client, stage="Link sent", stuck="1", q="ali") == ["Alice"]
    assert names(client, stage="Link sent", q="cara") == []
    assert names(client, sort="stage") == ["Alice", "Bobby", "Cara", "Dan"]
    created = rows(client, sort="created")["students"]
    assert [r["created_at"] for r in created] == sorted((r["created_at"] for r in created), reverse=True)
    assert names(client, stuck="1", stage="Onboarded") == []


def test_search_text_is_literal_not_a_regex(client):
    mk(name="A.B"); mk(name="AxB"); mk(name="x(y")
    assert names(client, q=".") == ["A.B"] and names(client, q="(") == ["x(y"] and names(client, q=".*") == []


def test_invalid_params_are_safe(client):
    seed_mix()
    base = names(client)
    for bad in ({"stage": "Nope"}, {"stage": "' || 1"}, {"sort": "drop"}, {"page": "abc"}, {"page": "-3"}, {"page": "0"}, {"attention": "maybe"}, {"stuck": "x"}):
        assert names(client, **bad) == base, bad
    assert rows(client, page="99999")["page"] == 1
    assert client.get("/admin", params={"stage": "<script>", "q": "<b>", "page": "zz"}).status_code == 200
    assert P.parse_params({"stage": "Link sent"})["stage"] == "Link sent" and P.parse_params({"stage": "link sent"})["stage"] is None


def test_pagination(client):
    now = timeutil.now()
    db.get_db().students.insert_many([{"_id": ObjectId(), "student_name": f"S{i:03d}", "parent_name": "P", "created_at": now - timedelta(minutes=i), "link_sent_at": now - timedelta(minutes=i)} for i in range(120)])
    d1, d2, d3 = rows(client), rows(client, page="2"), rows(client, page="3")
    assert (d1["total"], d1["pages"], len(d1["students"])) == (120, 3, 50) and len(d2["students"]) == 50 and len(d3["students"]) == 20
    ids = [r["student_id"] for d in (d1, d2, d3) for r in d["students"]]
    assert len(set(ids)) == 120
    assert rows(client, page="9")["page"] == 3
    html = client.get("/admin?page=2").text
    assert "Page 2 of 3" in html and "Previous" in html and "Next" in html and "page=3" in html and "page=1" in html


def test_empty_states(client):
    html = client.get("/admin").text
    assert "No students yet" in html and "<table" not in html
    mk(name="Only")
    assert "No students match" in client.get("/admin", params={"q": "zzz"}).text


# ---------- html specifics ----------
def test_summary_links_filter_form_and_nav(client):
    seed_mix()
    html = client.get("/admin").text
    assert 'href="/admin?stage=Link+sent"' in html and "Link sent: 2" in html and 'href="/admin">Pipeline</a>' in html
    assert 'name="attention"' in html and 'name="stuck"' in html and 'name="q"' in html
    filtered = client.get("/admin", params={"stage": "Link sent", "stuck": "1"}).text
    assert "Alice</a>" in filtered and "Bobby</a>" not in filtered and "(1 of 4 students)" in filtered


def test_autoescape(client):
    mk(name="<script>alert(1)</script>", parent="<img src=x onerror=1>")
    html = client.get("/admin", params={"q": "<script>"}).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "<img src=x" not in html
    assert "<b>" not in client.get("/admin", params={"q": "<b>"}).text


def test_auth_cases(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        r = c.get("/admin", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        assert c.get("/admin/", follow_redirects=False).status_code == 303
        assert c.post("/admin", follow_redirects=False).status_code in (401, 405)
        assert c.get("/admin/api/students/stages").status_code == 401
        assert c.get("/admin", headers=HA).status_code == 200                                # header auth works on the page
        c.post("/admin/login", data={"password": "pw"})
        assert c.get("/admin").status_code == 200
        r = c.get("/admin/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin"
        assert c.get("/admin/trials/new").status_code == 200 and c.get("/admin/questions").status_code == 200   # other pages still work


def test_json_and_html_are_consistent(client):
    seed_mix()
    j = rows(client, stage="Link sent")
    html = client.get("/admin", params={"stage": "Link sent"}).text
    for r in j["students"]:
        assert f'/admin/students/{r["student_id"]}' in html and r["stage"] in html
    assert html.index("Alice") < html.index("Bobby") and [r["student_name"] for r in j["students"]] == ["Alice", "Bobby"]
    assert f"({j['total']} of {j['total_all']} students)" in html


# ---------- performance ----------
def test_1000_students_fast_and_constant_query_count(client, monkeypatch):
    now = timeutil.now()
    docs = []
    for i in range(1000):
        d = {"_id": ObjectId(), "student_name": f"Student {i}", "parent_name": f"Parent {i}", "source": "razorpay" if i % 2 else "trial", "cro_id": f"cro_{i % 2 + 1}",
             "created_at": now - timedelta(hours=i % 50), "link_sent_at": now - timedelta(hours=i % 50), "form_reminders_sent": i % 7}
        if i % 3 == 0:
            d["form_completed_at"] = now - timedelta(hours=i % 40)
        docs.append(d)
    db.get_db().students.insert_many(docs)
    calls = []
    for name in ("find", "find_one", "count_documents", "aggregate", "distinct"):
        real = getattr(Collection, name)
        monkeypatch.setattr(Collection, name, (lambda real, name: lambda self, *a, **k: (calls.append(name), real(self, *a, **k))[1])(real, name))
    t = time.perf_counter()
    r = client.get("/admin")
    elapsed = time.perf_counter() - t
    assert r.status_code == 200 and "Page 1 of 20" in r.text and elapsed < 2, elapsed
    n1000 = len(calls)
    calls.clear()
    db.get_db().students.delete_many({"student_name": {"$regex": "^Student [1-9]"}})
    client.get("/admin")
    assert len(calls) == n1000 and n1000 <= 12, (len(calls), n1000)
