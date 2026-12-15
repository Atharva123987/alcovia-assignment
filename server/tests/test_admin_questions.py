import json
from urllib.parse import urlencode

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.main import app
from app.services import question_tree as Q

HA = {"X-Admin-Password": "pw"}
APP = {"X-App-Secret": "dev_app_secret"}
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.delenv("APP_SHARED_SECRET", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        c.post("/admin/login", data={"password": "pw"}, follow_redirects=False)       # cookie session
        yield c


def post(c, path, **f):
    return c.post(path, content=urlencode(f), headers=FORM, follow_redirects=False)


def node_form(**kw):
    base = {"mode": "new", "key": "extra", "text": "Extra question?", "type": "single_choice", "order": "55",
            "options": "a|Option A\nb|Option B", "show_if": "", "exclude_if": "", "active": "on"}
    return base | kw


def stored(key):
    return db.get_db().question_nodes.find_one({"key": key})


def student(login=True):
    d = {"_id": ObjectId(), "created_at": timeutil.now(), "student_name": "Riya"}
    if login:
        d["first_app_login_at"] = timeutil.now()
    db.get_db().students.insert_one(d)
    return str(d["_id"])


def nxt(c, sid):
    r = c.get("/api/app/onboarding/next", params={"student_id": sid}, headers=APP)
    return r.json()


def ans(c, sid, k, v):
    return c.post("/api/app/onboarding/answer", json={"student_id": sid, "question_key": k, "value": v}, headers=APP)


def get_keys(c, sid):
    return [a["key"] for a in nxt(c, sid)["answers"]]


# ---------- add -> student sees it, no restart ----------
def test_added_question_ordering_and_condition_both_ways(client):
    cond = json.dumps({"q": "exam_prep", "op": "eq", "value": "no"})
    assert post(client, "/admin/questions", **node_form(key="exam_plan", text="Plan B?", order="45", show_if=cond)).status_code == 303
    no, yes = student(), student()
    for sid, v in ((no, "no"), (yes, "yes")):
        ans(client, sid, "grade", "9"); ans(client, sid, "exam_prep", v)
    assert nxt(client, no)["question"]["key"] == "exam_plan" and nxt(client, no)["question"]["text"] == "Plan B?"
    assert nxt(client, yes)["question"]["key"] == "exam_which"
    asked = []
    for sid in (yes,):
        r = nxt(client, sid)
        while not r["done"]:
            asked.append(r["question"]["key"]); q = r["question"]
            r = ans(client, sid, q["key"], "hello" if q["type"] == "text" else [q["options"][0]["value"]] if q["type"] == "multi_choice" else q["options"][0]["value"]).json()
    assert "exam_plan" not in asked                                                    # condition not met: never shown


def test_text_edit_applies_immediately_to_the_student_api(client):
    sid = student()
    assert nxt(client, sid)["question"]["text"] == "Which grade is the student in?"
    r = post(client, "/admin/questions", **node_form(mode="edit", key="grade", text="Which class are you in?", type="single_choice", order="10",
                                                       options="\n".join(f"{o['value']}|{o['label']}" for o in stored("grade")["options"])))
    assert r.status_code == 303
    assert nxt(client, sid)["question"]["text"] == "Which class are you in?"


# ---------- validation inline ----------
@pytest.mark.parametrize("over,msg", [
    ({"show_if": "{not json"}, "not valid JSON"),
    ({"show_if": json.dumps({"q": "exam_prep", "op": "like", "value": "yes"})}, "unknown op"),
    ({"show_if": json.dumps({"q": "ghost", "op": "answered"})}, "unknown question"),
    ({"order": "5", "show_if": json.dumps({"q": "exam_prep", "op": "answered"})}, "EARLIER"),
    ({"show_if": json.dumps({"q": "exam_prep", "op": "eq", "value": "maybe"})}, "not among the options"),
    ({"exclude_if": json.dumps({"all": []})}, "non-empty list"),
    ({"options": "a|A"}, "at least 2"), ({"options": "justvalue\nb|B"}, "value|Label"),
    ({"options": "a|A\na|Again"}, "duplicate option"), ({"order": "abc"}, "whole number"), ({"order": "10"}, "duplicate order"),
    ({"key": "Bad Key"}, "slug"), ({"text": ""}, "text must be"), ({"type": "radio"}, "type must be"), ({"key": "grade"}, "already exists"),
])
def test_invalid_input_is_400_inline_values_kept_and_nothing_saved(client, over, msg):
    before = db.get_db().question_nodes.count_documents({})
    r = post(client, "/admin/questions", **(node_form(text="My <kept> text") | over))
    if "text" in over:
        assert r.status_code == 400 and msg in r.text
        return
    assert r.status_code == 400 and msg in r.text.replace("&#34;", '"').replace("&#39;", "'")
    assert "My &lt;kept&gt; text" in r.text                                              # entered values kept (and escaped)
    assert db.get_db().question_nodes.count_documents({}) == before


def test_edit_that_breaks_dependants_is_rejected_with_a_clear_message(client):
    opts = "no|No\nmaybe|Maybe"                                                          # drops 'yes' that exam_which relies on
    r = post(client, "/admin/questions", **node_form(mode="edit", key="exam_prep", text="Exam?", order="20", options=opts))
    assert r.status_code == 400 and "not among the options" in r.text
    assert [o["value"] for o in stored("exam_prep")["options"]] == ["yes", "no"]
    r = post(client, "/admin/questions", **node_form(mode="edit", key="exam_prep", text="Exam?", order="35", options="yes|Yes\nno|No"))
    assert r.status_code == 400 and "EARLIER" in r.text and stored("exam_prep")["order"] == 20
    assert post(client, "/admin/questions", **node_form(mode="edit", key="ghost")).status_code == 400


# ---------- delete ----------
def test_delete_blocked_when_referenced_and_works_when_not(client):
    r = post(client, "/admin/questions/exam_prep/delete")
    assert r.status_code == 409 and "exam_which" in r.text and "study_goal" in r.text and stored("exam_prep")
    assert post(client, "/admin/questions/anything_else/delete").status_code == 303 and stored("anything_else") is None
    assert post(client, "/admin/questions/anything_else/delete").status_code == 404


# ---------- edit page / answers ----------
def test_edit_page_shows_answered_count_and_edit_keeps_answers(client):
    a, b = student(), student()
    ans(client, a, "grade", "9"); ans(client, b, "grade", "10")
    page = client.get("/admin/questions/grade")
    assert page.status_code == 200 and "2 student(s) have answered" in page.text and "readonly" in page.text
    opts = "\n".join(f"{o['value']}|{o['label']}" for o in stored("grade")["options"])
    assert post(client, "/admin/questions", **node_form(mode="edit", key="grade", text="Grade?", order="10", options=opts)).status_code == 303
    assert db.get_db().answers.count_documents({"question_key": "grade"}) == 2
    assert client.get("/admin/questions/ghost").status_code == 404


# ---------- reorder ----------
def test_move_up_and_down_swaps_orders_and_keeps_tree_valid(client):
    assert post(client, "/admin/questions/interests/move", direction="up").status_code == 303        # interests(60) <-> study_goal(50)
    assert stored("interests")["order"] == 50 and stored("study_goal")["order"] == 60
    Q.validate_tree(Q.list_nodes())
    assert post(client, "/admin/questions/interests/move", direction="down").status_code == 303
    assert stored("interests")["order"] == 60 and stored("study_goal")["order"] == 50
    assert post(client, "/admin/questions/grade/move", direction="up").status_code == 303            # already first: no-op
    assert stored("grade")["order"] == 10
    assert post(client, "/admin/questions/grade/move", direction="sideways").status_code == 400
    assert post(client, "/admin/questions/ghost/move", direction="up").status_code == 400


def test_move_that_would_break_a_condition_is_rejected_and_changes_nothing(client):
    before = {n["key"]: n["order"] for n in Q.list_nodes()}
    r = post(client, "/admin/questions/exam_which/move", direction="up")                              # above exam_prep it depends on? 20 <-> 30: yes
    assert r.status_code == 400 and "EARLIER" in r.text
    r = post(client, "/admin/questions/exam_prep/move", direction="down")
    assert r.status_code == 400 and {n["key"]: n["order"] for n in Q.list_nodes()} == before


# ---------- auth ----------
def test_auth_cases(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        for path in ("/admin/questions", "/admin/questions/new", "/admin/questions/grade", "/admin/questions/preview"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        assert post(c, "/admin/questions", **node_form()).status_code == 401
        assert post(c, "/admin/questions/grade/delete").status_code == 401
        assert post(c, "/admin/questions/grade/move", direction="down").status_code == 401
        assert c.get("/admin/api/questions").status_code == 401
        assert c.put("/admin/api/questions/x", json={}).status_code == 401 and c.delete("/admin/api/questions/x").status_code == 401
        assert c.get("/admin/api/questions", headers={"X-App-Secret": "dev_app_secret"}).status_code == 401
        assert c.get("/admin/questions", headers=HA).status_code == 200                              # header auth on pages
        assert c.post("/admin/questions", content=urlencode(node_form()), headers={**FORM, **HA}, follow_redirects=False).status_code == 303
        assert db.get_db().question_nodes.find_one({"key": "extra"})
        c.post("/admin/login", data={"password": "pw"})
        assert c.get("/admin/questions").status_code == 200                                          # cookie auth


def test_session_cookie_is_samesite_strict_httponly(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        h = c.post("/admin/login", data={"password": "pw"}, follow_redirects=False).headers["set-cookie"].lower()
        assert "samesite=strict" in h and "httponly" in h


# ---------- rendering ----------
def test_list_page_content_nav_and_autoescape(client):
    xss = "<script>alert(1)</script>"
    assert post(client, "/admin/questions", **node_form(key="xss_q", text=xss, order="500", options=f"a|{xss}\nb|B")).status_code == 303
    page = client.get("/admin/questions").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "exam_prep = yes" in page and "Move up" in page and 'href="/admin/questions/new"' in page and "Grant trial" in page
    edit = client.get("/admin/questions/xss_q").text
    assert "<script>alert(1)</script>" not in edit
    assert "Question key" in client.get("/admin/questions/new").text and "value|Label" in client.get("/admin/questions/new").text


def test_login_page_has_no_nav(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri); monkeypatch.setenv("ADMIN_PASSWORD", "pw"); monkeypatch.setenv("WORKER_ENABLED", "0")
    with TestClient(app) as c:
        assert "Grant trial" not in c.get("/admin/login").text


# ---------- preview ----------
def test_preview_shows_branching_with_the_pure_engine(client):
    p = client.get("/admin/questions/preview", params={"a_grade": "9", "a_exam_prep": "no"}).text
    assert "NEXT" in p
    row = lambda k: next(l for l in p.split("<tr") if f"<code>{k}</code>" in l)
    assert "not asked" in row("exam_which") and "NEXT" in row("study_goal") and "answered" in row("exam_prep")
    p = client.get("/admin/questions/preview", params={"a_grade": "9", "a_exam_prep": "yes"}).text
    assert "NEXT" in [l for l in p.split("<tr") if "<code>exam_which</code>" in l][0]
    assert client.get("/admin/questions/preview", params={"a_ghost": "x", "a_grade": "nonsense"}).status_code == 200
    assert db.get_db().answers.count_documents({}) == 0


# ---------- JSON API ----------
def test_json_api_mirrors_the_service(client):
    r = client.get("/admin/api/questions", headers=HA)
    assert r.status_code == 200 and len(r.json()["questions"]) == 10 and "_id" not in r.json()["questions"][0]
    body = {"text": "API question?", "type": "text", "order": 600}
    r = client.put("/admin/api/questions/api_q", json=body, headers=HA)
    assert r.status_code == 200 and r.json()["key"] == "api_q" and stored("api_q")["text"] == "API question?"
    assert client.put("/admin/api/questions/api_q", json={**body, "key": "other"}, headers=HA).status_code == 400
    bad = client.put("/admin/api/questions/api_q", json={**body, "show_if": {"q": "ghost", "op": "answered"}}, headers=HA)
    assert bad.status_code == 400 and "unknown question" in bad.json()["detail"]
    assert client.delete("/admin/api/questions/exam_prep", headers=HA).status_code == 409
    assert "exam_which" in client.delete("/admin/api/questions/exam_prep", headers=HA).json()["detail"]
    assert client.delete("/admin/api/questions/api_q", headers=HA).status_code == 200 and stored("api_q") is None
    assert client.delete("/admin/api/questions/api_q", headers=HA).status_code == 404
