import copy

import pytest

from app import db
from app.db.seed import seed
from app.services import question_tree as Q

E = {"all": [{"q": "exam_prep", "op": "eq", "value": "yes"}]}


def nodes():
    return [{**copy.deepcopy(q), "active": True} for q in Q.SEED_QUESTIONS]


def col():
    return db.get_db().question_nodes


def node(**kw):
    return {"key": "extra", "text": "Extra?", "type": "text", "order": 500} | kw


# ---------- seed ----------
def test_seed_loads_once_and_is_a_valid_tree(database):
    assert col().count_documents({}) == len(Q.SEED_QUESTIONS) == 10
    Q.validate_tree(Q.list_nodes())
    n = col().find_one({"key": "grade"})
    assert n["active"] is True and n["created_at"] and n["updated_at"] and n["show_if"] is None


def test_restart_does_not_duplicate_and_edits_survive(database):
    Q.upsert_node({**{k: v for k, v in col().find_one({"key": "grade"}).items() if k != "_id"}, "text": "Edited grade text?"})
    col().delete_one({"key": "mentor_pref"})  # a seed question missing in an existing dev DB
    seed(db.get_db())
    seed(db.get_db())
    assert col().count_documents({}) == 10
    assert col().find_one({"key": "grade"})["text"] == "Edited grade text?"
    assert col().find_one({"key": "mentor_pref"}) is not None  # missing one merged back by key


def test_competitive_exam_branch_is_pure_data(database):
    by = {n["key"]: n for n in Q.list_nodes()}
    for k in ("exam_which", "exam_hours"):
        assert by[k]["show_if"] == E and by[k]["exclude_if"] is None
    assert by["study_goal"]["show_if"] == {"all": [{"q": "exam_prep", "op": "eq", "value": "no"}]}
    assert by["business_stage"]["show_if"]["all"][0] == {"q": "business_idea", "op": "eq", "value": "yes"}
    assert {o["value"] for o in by["exam_which"]["options"]} == {"jee", "neet", "clat", "sat", "other"}
    assert by["interests"]["type"] == "multi_choice" and by["anything_else"]["type"] == "text"


# ---------- validate_node ----------
def test_valid_nodes_pass():
    base = nodes()
    Q.validate_node(node(show_if=E), base)
    Q.validate_node(
        node(show_if={"any": [{"q": "grade", "op": "in", "value": ["11", "12"]}, {"not": {"q": "interests", "op": "answered"}}]}, exclude_if={"q": "exam_which", "op": "not_in", "value": ["other"]}),
        base,
    )
    Q.validate_node(node(type="single_choice", options=[{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]), base)


@pytest.mark.parametrize(
    "bad,why",
    [
        ({"key": "Bad Key"}, "slug"),
        ({"key": ""}, "slug"),
        ({"key": "1abc"}, "slug"),
        ({"key": 5}, "slug"),
        ({"text": ""}, "text"),
        ({"text": "x" * 301}, "text"),
        ({"type": "radio"}, "type"),
        ({"order": "5"}, "order"),
        ({"order": -1}, "order"),
        ({"order": True}, "order"),
        ({"active": "yes"}, "active"),
        ({"options": [{"value": "a", "label": "A"}]}, "text question has no options"),
        ({"show_if": "x"}, "object"),
        ({"exclude_if": []}, "object"),
    ],
)
def test_bad_shape_rejected(bad, why):
    with pytest.raises(Q.TreeError, match=why):
        Q.validate_node(node(**bad), nodes())


def test_not_a_dict_rejected():
    with pytest.raises(Q.TreeError):
        Q.validate_node("nope", [])


@pytest.mark.parametrize(
    "opts,why",
    [
        ([], "at least 2"),
        ([{"value": "a", "label": "A"}], "at least 2"),
        ([{"value": "a", "label": "A"}, {"value": "a", "label": "B"}], "duplicate option"),
        ([{"value": "a"}, {"value": "b", "label": "B"}], "value,label"),
        ([{"value": "", "label": "A"}, {"value": "b", "label": "B"}], "non-empty"),
        ([{"value": "a", "label": "A", "x": 1}, {"value": "b", "label": "B"}], "value,label"),
        (["a", "b"], "value,label"),
    ],
)
def test_choice_options_rules(opts, why):
    with pytest.raises(Q.TreeError, match=why):
        Q.validate_node(node(type="single_choice", options=opts), [])


@pytest.mark.parametrize(
    "cond,why",
    [
        ({}, "non-empty object"),
        ({"q": "grade", "op": "like", "value": "9"}, "unknown op"),
        ({"q": "grade", "value": "9"}, "unknown op"),
        ({"q": "ghost", "op": "eq", "value": "x"}, "unknown question"),
        ({"q": "grade", "op": "eq", "value": "99"}, "not among the options"),
        ({"q": "grade", "op": "in", "value": ["9", "99"]}, "not among the options"),
        ({"q": "grade", "op": "in", "value": "9"}, "non-empty list"),
        ({"q": "grade", "op": "in", "value": []}, "non-empty list"),
        ({"q": "grade", "op": "eq"}, "needs a value"),
        ({"q": "grade", "op": "answered", "value": "9"}, "no value"),
        ({"q": "grade", "op": "eq", "value": 9}, "non-empty strings"),
        ({"q": "grade", "op": "eq", "value": ["9"]}, "non-empty strings"),
        ({"q": "grade", "op": "eq", "value": "9", "extra": 1}, "unknown field"),
        ({"all": []}, "non-empty list"),
        ({"all": "x"}, "non-empty list"),
        ({"xor": []}, "unknown condition key"),
        ({"all": [], "any": []}, "exactly one"),
        ({"not": []}, "non-empty object"),
        ({"all": [{"q": "grade", "op": "eq", "value": "9"}, {"q": "zzz", "op": "answered"}]}, "unknown question"),
    ],
)
def test_bad_conditions_rejected(cond, why):
    for f in ("show_if", "exclude_if"):
        with pytest.raises(Q.TreeError, match=why):
            Q.validate_node(node(**{f: cond}), nodes())


def test_forward_and_self_references_rejected():
    with pytest.raises(Q.TreeError, match="EARLIER"):
        Q.validate_node(node(order=5, show_if={"q": "grade", "op": "answered"}), nodes())  # grade is order 10
    with pytest.raises(Q.TreeError, match="unknown question"):  # a node never sees itself, so a self reference is dangling
        Q.validate_node(node(key="grade", order=10, type="single_choice", options=Q.YES_NO, show_if={"q": "grade", "op": "answered"}), nodes() + [])
    own = node(key="loopy", order=600, show_if={"q": "loopy", "op": "answered"})
    with pytest.raises(Q.TreeError, match="unknown question"):
        Q.validate_node(own, nodes() + [own])
    with pytest.raises(Q.TreeError, match="EARLIER"):  # whole-tree check sees the self ref
        Q.validate_tree(nodes() + [own])
    with pytest.raises(Q.TreeError, match="EARLIER"):  # same order = not earlier
        Q.validate_node(node(order=10, show_if={"q": "grade", "op": "answered"}), nodes())


def test_condition_on_text_question_accepts_any_string_and_depth_is_limited():
    Q.validate_node(node(show_if={"q": "anything_else", "op": "eq", "value": "whatever"}, order=600), nodes())
    deep = {"q": "grade", "op": "answered"}
    for _ in range(9):
        deep = {"not": deep}
    with pytest.raises(Q.TreeError, match="deeper"):
        Q.validate_node(node(show_if=deep, order=600), nodes())


# ---------- validate_tree ----------
def test_tree_valid():
    Q.validate_tree(nodes())
    Q.validate_tree([])


def test_tree_duplicate_keys_and_orders():
    n = nodes()
    with pytest.raises(Q.TreeError, match="duplicate key"):
        Q.validate_tree(n + [dict(n[0], order=999)])
    with pytest.raises(Q.TreeError, match="duplicate order"):
        Q.validate_tree(n + [node(order=10)])


def test_tree_dangling_forward_and_cycles():
    n = nodes()
    n[2]["show_if"] = {"q": "ghost", "op": "answered"}
    with pytest.raises(Q.TreeError, match="unknown question"):
        Q.validate_tree(n)
    a = {"key": "qa", "text": "A", "type": "text", "order": 1, "show_if": {"q": "qb", "op": "answered"}}
    b = {"key": "qb", "text": "B", "type": "text", "order": 2, "show_if": {"q": "qa", "op": "answered"}}
    with pytest.raises(Q.TreeError, match="EARLIER"):  # a cycle necessarily contains a forward ref
        Q.validate_tree([a, b])


def test_cycle_detector_itself_catches_cycles_even_if_order_check_were_bypassed(monkeypatch):
    monkeypatch.setattr(Q, "_check_condition", lambda *a, **k: None)
    a = {"key": "qa", "text": "A", "type": "text", "order": 1, "show_if": {"q": "qb", "op": "answered"}}
    b = {"key": "qb", "text": "B", "type": "text", "order": 2, "show_if": {"q": "qa", "op": "answered"}}
    with pytest.raises(Q.TreeError, match="cycle"):
        Q.validate_tree([a, b])


# ---------- CRUD ----------
def test_upsert_create_edit_keeps_created_at_and_validates(database):
    c = Q.upsert_node(node(show_if=E))
    assert c["created_at"] == c["updated_at"] and c["options"] == [] and c["active"] is True
    e = Q.upsert_node(node(text="Changed?", show_if=E))
    assert e["text"] == "Changed?" and e["created_at"] == c["created_at"] and e["updated_at"] >= c["updated_at"]
    assert col().count_documents({"key": "extra"}) == 1
    with pytest.raises(Q.TreeError):
        Q.upsert_node(node(key="bad", show_if={"q": "nope", "op": "answered"}))
    assert col().find_one({"key": "bad"}) is None
    with pytest.raises(Q.TreeError, match="duplicate order"):
        Q.upsert_node(node(key="other", order=10))


def test_edit_that_breaks_a_dependent_question_is_rejected(database):
    base = col().find_one({"key": "exam_prep"})
    clean = {k: v for k, v in base.items() if k not in ("_id", "created_at", "updated_at")}
    with pytest.raises(Q.TreeError, match="not among the options"):  # drops the 'yes' option exam_which relies on
        Q.upsert_node(clean | {"options": Q.YES_NO[1:] + [{"value": "maybe", "label": "Maybe"}]})
    with pytest.raises(Q.TreeError, match="EARLIER"):  # moving it after its dependants
        Q.upsert_node(clean | {"order": 35})
    assert col().find_one({"key": "exam_prep"})["order"] == 20


def test_delete_blocked_when_referenced_and_allowed_when_not(database):
    with pytest.raises(Q.TreeError, match="exam_which"):
        Q.delete_node("exam_prep")
    assert col().find_one({"key": "exam_prep"}) is not None
    assert Q.referenced_by("exam_prep") == ["exam_which", "exam_hours", "study_goal"] or set(Q.referenced_by("exam_prep")) == {"exam_which", "exam_hours", "study_goal"}
    assert Q.delete_node("anything_else") is True and Q.delete_node("anything_else") is False
    for k in ("exam_which", "exam_hours", "study_goal"):
        assert Q.delete_node(k)
    assert Q.delete_node("exam_prep")  # now unreferenced
    Q.validate_tree(Q.list_nodes())


def test_delete_blocked_when_referenced_from_exclude_if_too(database):
    Q.upsert_node(node(order=600, exclude_if={"q": "interests", "op": "in", "value": ["coding"]}))
    with pytest.raises(Q.TreeError, match="extra"):
        Q.delete_node("interests")


def test_answers_survive_editing_and_deleting_a_question(database):
    d = db.get_db()
    d.answers.insert_one({"student_id": "s1", "question_key": "anything_else", "value": "hello"})
    d.answers.insert_one({"student_id": "s1", "question_key": "grade", "value": "9"})
    g = {k: v for k, v in col().find_one({"key": "grade"}).items() if k != "_id"}
    Q.upsert_node(g | {"text": "Which class?"})
    Q.delete_node("anything_else")
    assert d.answers.count_documents({"student_id": "s1"}) == 2


def test_list_nodes_sorted_and_active_filter(database):
    Q.upsert_node(node(order=5, key="first", active=False))
    assert [n["key"] for n in Q.list_nodes()][0] == "first"
    assert "first" not in [n["key"] for n in Q.list_nodes(include_inactive=False)]
    assert [n["order"] for n in Q.list_nodes()] == sorted(n["order"] for n in Q.list_nodes())
