import copy
import logging
import random

import pytest
from bson import ObjectId

from app import db
from app.core import timeutil
from app.services import question_engine as E
from app.services import question_tree as Q

SEED = [{**copy.deepcopy(q), "active": True} for q in Q.SEED_QUESTIONS]
EXAM = {"exam_which", "exam_hours"}


def nxt(answers, nodes=SEED):
    r = E.next_question_from(nodes, answers)
    return r["question"]["key"] if r["question"] else None


def walk(answer_for, nodes=SEED, start=None):
    """Follow the engine to the end; answer_for(node) gives the value. Returns the keys asked, in order."""
    answers, asked = dict(start or {}), []
    for _ in range(100):
        q = E.next_question_from(nodes, answers)["question"]
        if q is None:
            return asked, answers
        asked.append(q["key"])
        answers[q["key"]] = answer_for(q)
    raise AssertionError("did not terminate")


def pick(overrides):
    def f(q):
        if q["key"] in overrides:
            return overrides[q["key"]]
        if q["type"] == "text":
            return "hello"
        if q["type"] == "multi_choice":
            return [q["options"][0]["value"]]
        return q["options"][0]["value"]
    return f


# ---------- pure core ----------
def test_no_exam_path_never_asks_exam_questions_and_asks_study_goal():
    asked, _ = walk(pick({"exam_prep": "no"}))
    assert not EXAM & set(asked) and "study_goal" in asked
    assert asked[:3] == ["grade", "exam_prep", "study_goal"]


def test_yes_path_asks_exam_questions_not_study_goal():
    asked, _ = walk(pick({"exam_prep": "yes"}))
    assert EXAM <= set(asked) and "study_goal" not in asked and asked[:4] == ["grade", "exam_prep", "exam_which", "exam_hours"]


def test_business_branch():
    asked, _ = walk(pick({"business_idea": "yes"}))
    assert "business_stage" in asked
    asked, _ = walk(pick({"business_idea": "no"}))
    assert "business_stage" not in asked


def test_deterministic_regardless_of_dict_and_node_order():
    a = {"grade": "9", "exam_prep": "no", "study_goal": "grades"}
    b = dict(reversed(list(a.items())))
    shuffled = random.Random(1).sample(SEED, len(SEED))
    assert nxt(a) == nxt(b) == nxt(a, shuffled) == "interests"
    assert E.next_question_from(SEED, a)["effective"] == E.next_question_from(shuffled, b)["effective"]


def test_editing_an_earlier_answer_ignores_dependants_without_deleting_and_flip_back_restores():
    yes = {"grade": "9", "exam_prep": "yes", "exam_which": "jee", "exam_hours": "gt20"}
    r = E.next_question_from(SEED, yes)
    assert r["answered_count"] == 4 and r["question"]["key"] == "interests"
    flipped = yes | {"exam_prep": "no"}
    r = E.next_question_from(SEED, flipped)
    assert r["question"]["key"] == "study_goal" and r["answered_count"] == 2
    assert r["ignored"] == ["exam_hours", "exam_which"] and set(r["effective"]) == {"grade", "exam_prep"}
    back = E.next_question_from(SEED, flipped | {"exam_prep": "yes"})
    assert back["effective"] == yes and back["question"]["key"] == "interests"


def chain_nodes():
    mk = lambda k, o, **kw: {"key": k, "text": k, "type": "single_choice", "order": o, "active": True, "options": Q.YES_NO, **kw}
    return [mk("a", 1), mk("b", 2, show_if={"q": "a", "op": "eq", "value": "yes"}), mk("c", 3, show_if={"q": "b", "op": "eq", "value": "yes"}),
            mk("d", 4, show_if={"q": "c", "op": "answered"}), mk("e", 5)]


def test_transitive_chain_collapses():
    n = chain_nodes()
    full = {"a": "yes", "b": "yes", "c": "yes", "d": "no", "e": "no"}
    assert E.next_question_from(n, full)["done"] and E.next_question_from(n, full)["answered_count"] == 5
    r = E.next_question_from(n, full | {"a": "no"})                    # b, c, d all become ineffective
    assert set(r["effective"]) == {"a", "e"} and r["ignored"] == ["b", "c", "d"] and r["done"]
    r = E.next_question_from(n, full | {"b": "no"})                    # c and d drop, a/b/e stay
    assert set(r["effective"]) == {"a", "b", "e"}


def test_multi_choice_membership_and_overlap_semantics():
    n = [{"key": "m", "text": "m", "type": "multi_choice", "order": 1, "active": True, "options": Q._o(("x", "X"), ("y", "Y"), ("z", "Z"))},
         {"key": "has_x", "text": "t", "type": "text", "order": 2, "active": True, "show_if": {"q": "m", "op": "eq", "value": "x"}},
         {"key": "no_x", "text": "t", "type": "text", "order": 3, "active": True, "show_if": {"q": "m", "op": "ne", "value": "x"}},
         {"key": "yz", "text": "t", "type": "text", "order": 4, "active": True, "show_if": {"q": "m", "op": "in", "value": ["y", "z"]}},
         {"key": "none_yz", "text": "t", "type": "text", "order": 5, "active": True, "show_if": {"q": "m", "op": "not_in", "value": ["y", "z"]}}]
    def eligible(v):
        return E.analyse(n, {"m": v})["eligible"] - {"m"}
    assert eligible(["x"]) == {"has_x", "none_yz"}
    assert eligible(["x", "y"]) == {"has_x", "yz"}
    assert eligible(["z"]) == {"no_x", "yz"}
    assert E.analyse(n, {})["eligible"] == {"m"}                        # unanswered: eq/ne/in/not_in are all false


def test_all_any_not_and_exclude_if():
    n = chain_nodes()
    n[4] = dict(n[4], show_if={"any": [{"q": "a", "op": "eq", "value": "yes"}, {"not": {"q": "b", "op": "answered"}}]},
                exclude_if={"all": [{"q": "a", "op": "eq", "value": "yes"}, {"q": "b", "op": "eq", "value": "no"}]})
    assert "e" in E.analyse(n, {"a": "yes", "b": "yes"})["eligible"]
    assert "e" not in E.analyse(n, {"a": "yes", "b": "no"})["eligible"]       # excluded
    assert "e" in E.analyse(n, {"a": "no"})["eligible"]                        # b unanswered -> not(answered)
    assert "e" in E.analyse(n, {})["eligible"]                                 # nothing answered: not(b answered) is true
    assert "e" not in E.analyse(n, {"a": "yes", "b": "no"})["eligible"]


def test_empty_tree_and_all_inactive_are_done():
    assert E.next_question_from([], {})["done"] and E.next_question_from([], {})["question"] is None
    off = [dict(n, active=False) for n in SEED]
    assert E.next_question_from(off, {})["done"]


def test_inactive_question_is_skipped_and_its_answer_ignored():
    n = copy.deepcopy(SEED)
    next(x for x in n if x["key"] == "exam_prep")["active"] = False
    r = E.next_question_from(n, {"grade": "9", "exam_prep": "yes"})
    assert r["question"]["key"] == "interests" and "exam_prep" in r["ignored"]       # exam_prep unanswered -> dependants not eligible
    assert "study_goal" not in E.analyse(n, {})["eligible"]


@pytest.mark.parametrize("cond", [{"q": "ghost", "op": "eq", "value": "x"}, {"q": "grade", "op": "weird", "value": "9"}, {"nope": 1}, "str", [],
                                  {"all": []}, {"q": "grade", "op": "eq", "value": 5}, {"q": "grade", "op": "in", "value": "9"}, {"q": "grade"}])
def test_malformed_stored_conditions_fail_closed_and_are_logged(cond, caplog):
    n = copy.deepcopy(SEED)
    n.append({"key": "bad", "text": "bad", "type": "text", "order": 999, "active": True, "show_if": cond})
    n.append({"key": "bad2", "text": "bad2", "type": "text", "order": 1000, "active": True, "exclude_if": cond})
    with caplog.at_level(logging.WARNING, logger="alcovia.questions"):
        _, answers = walk(pick({"exam_prep": "no"}), n)                  # must terminate and never crash
    assert "bad" not in answers and "bad2" not in answers and "malformed condition" in caplog.text


def test_validate_value_per_type():
    single = SEED[0]; multi = SEED[5]; text = SEED[9]
    assert E.validate_value(single, "9") == "9" and E.validate_value(multi, ["coding", "design"]) == ["coding", "design"]
    assert E.validate_value(text, "  hi  ") == "hi" and E.validate_value(text, "x" * 1000) == "x" * 1000
    for node, bad in [(single, "99"), (single, ["9"]), (single, 9), (single, None), (single, True), (single, ""),
                      (multi, []), (multi, "coding"), (multi, ["coding", "coding"]), (multi, ["nope"]), (multi, [1]), (multi, None),
                      (text, ""), (text, "   "), (text, "x" * 1001), (text, 5), (text, True), (text, None), (text, float("nan")), (text, ["a"])]:
        with pytest.raises(E.InvalidAnswer):
            E.validate_value(node, bad)


def test_visible_questions_lists_effective_answers_in_order():
    v = E.visible_questions(SEED, {"exam_prep": "no", "grade": "9", "exam_which": "jee"})
    assert [x["key"] for x in v] == ["grade", "exam_prep"] and v[1]["answer"] == "no"


def test_random_walks_terminate_and_never_break_the_branch():
    rng = random.Random(7)
    by = {n["key"]: n for n in SEED}
    for _ in range(300):
        answers, prep = {}, None
        for _step in range(60):
            r = E.next_question_from(SEED, answers)
            q = r["question"]
            if q is None:
                break
            assert q["key"] in E.analyse(SEED, answers)["eligible"] and q["key"] not in r["effective"]
            if prep == "no":
                assert q["key"] not in EXAM
            if prep == "yes":
                assert q["key"] != "study_goal"
            if q["type"] == "text":
                answers[q["key"]] = "x"
            elif q["type"] == "multi_choice":
                answers[q["key"]] = rng.sample([o["value"] for o in q["options"]], rng.randint(1, 3))
            else:
                answers[q["key"]] = rng.choice(q["options"])["value"]
            if rng.random() < 0.25:                                    # the student goes back and changes an earlier answer
                k = rng.choice(list(answers))
                n = by[k]
                if n["type"] == "single_choice":
                    answers[k] = rng.choice(n["options"])["value"]
            prep = E.analyse(SEED, answers)["effective"].get("exam_prep")
        else:
            raise AssertionError("did not terminate")
        eff = E.analyse(SEED, answers)["effective"]
        if eff.get("exam_prep") == "no":
            assert not EXAM & set(eff)
        if eff.get("exam_prep") == "yes":
            assert "study_goal" not in eff


# ---------- DB-backed ----------
def new_student(login=True, **extra):
    d = {"_id": ObjectId(), "created_at": timeutil.now(), **extra}
    if login:
        d["first_app_login_at"] = timeutil.now()
    db.get_db().students.insert_one(d)
    return d["_id"]


def stored(sid):
    return {a["question_key"]: a for a in db.get_db().answers.find({"student_id": sid})}


def onboarded(sid):
    return db.get_db().students.find_one({"_id": sid}).get("onboarding_completed_at")


def test_first_login_required(database):
    sid = new_student(login=False)
    with pytest.raises(E.LoginRequired):
        E.next_question(sid)
    with pytest.raises(E.LoginRequired):
        E.record_answer(sid, "grade", "9")
    assert stored(sid) == {} and onboarded(sid) is None
    with pytest.raises(LookupError):
        E.next_question(ObjectId())


def test_record_answer_flow_and_next_question(database):
    sid = new_student()
    assert E.next_question(sid)["key"] == "grade"
    r = E.record_answer(sid, "grade", "10")
    assert r["question"]["key"] == "exam_prep" and r["answered_count"] == 1 and r["done"] is False and r["onboarded"] is False
    r = E.record_answer(sid, "exam_prep", "no")
    assert r["question"]["key"] == "study_goal"
    assert stored(sid)["grade"]["value"] == "10" and stored(sid)["grade"]["created_at"]


def test_ineligible_unknown_and_inactive_rejected(database):
    sid = new_student()
    E.record_answer(sid, "grade", "9"); E.record_answer(sid, "exam_prep", "no")
    with pytest.raises(E.NotEligible):
        E.record_answer(sid, "exam_which", "jee")
    with pytest.raises(E.NotEligible):
        E.record_answer(sid, "business_stage", "idea")                 # business_idea not answered yet
    with pytest.raises(E.UnknownQuestion):
        E.record_answer(sid, "ghost", "x")
    Q.upsert_node({**{k: v for k, v in db.get_db().question_nodes.find_one({"key": "mentor_pref"}).items() if k != "_id"}, "active": False})
    with pytest.raises(E.UnknownQuestion):
        E.record_answer(sid, "mentor_pref", "career")
    with pytest.raises(E.InvalidAnswer):
        E.record_answer(sid, "study_goal", "bogus")
    assert set(stored(sid)) == {"grade", "exam_prep"}


def test_idempotent_reanswer_and_update(database):
    sid = new_student()
    E.record_answer(sid, "grade", "9")
    first = stored(sid)["grade"]
    E.record_answer(sid, "grade", "9")
    assert stored(sid)["grade"] == first and db.get_db().answers.count_documents({"student_id": sid}) == 1
    E.record_answer(sid, "grade", "11")
    s = stored(sid)["grade"]
    assert s["value"] == "11" and s["created_at"] == first["created_at"] and s["updated_at"] >= first["updated_at"]
    assert db.get_db().answers.count_documents({"student_id": sid}) == 1


def test_db_edit_recomputes_keeps_rows_and_flip_back_restores(database):
    sid = new_student()
    for k, v in [("grade", "9"), ("exam_prep", "yes"), ("exam_which", "neet"), ("exam_hours", "5_10")]:
        E.record_answer(sid, k, v)
    assert E.progress(sid)["answered_count"] == 4
    r = E.record_answer(sid, "exam_prep", "no")
    assert r["question"]["key"] == "study_goal" and r["answered_count"] == 2 and r["ignored"] == ["exam_hours", "exam_which"]
    assert set(stored(sid)) == {"grade", "exam_prep", "exam_which", "exam_hours"}          # rows kept
    r = E.record_answer(sid, "exam_prep", "yes")
    assert r["answered_count"] == 4 and r["ignored"] == [] and r["question"]["key"] == "interests"


def finish(sid, overrides=None):
    f = pick(overrides or {"exam_prep": "no"})
    for _ in range(40):
        q = E.next_question(sid)
        if q is None:
            return
        E.record_answer(sid, q["key"], f(q))
    raise AssertionError


def test_completion_sets_onboarded_once_and_is_monotonic(database):
    sid = new_student()
    finish(sid)
    t = onboarded(sid)
    assert t is not None and E.next_question(sid) is None and E.progress(sid)["onboarded"]
    E.next_question(sid); E.record_answer(sid, "grade", "12")                              # re-answers do not move it
    assert onboarded(sid) == t
    Q.upsert_node({"key": "late", "text": "Added later?", "type": "text", "order": 999})   # admin adds a question afterwards
    assert E.next_question(sid)["key"] == "late" and onboarded(sid) == t                  # reopened, but still onboarded
    E.record_answer(sid, "exam_prep", "yes")                                               # flip: new exam questions eligible
    assert onboarded(sid) == t
    assert not any(k in db.get_db().students.find_one({"_id": sid}) for k in ("stage", "onboarding_stage"))


def test_empty_tree_completes_on_first_read(database):
    db.get_db().question_nodes.delete_many({})
    sid = new_student()
    assert E.next_question(sid) is None and onboarded(sid) is not None


def test_not_done_does_not_complete(database):
    sid = new_student()
    E.record_answer(sid, "grade", "9")
    assert onboarded(sid) is None


def test_two_students_are_isolated(database):
    a, b = new_student(), new_student()
    E.record_answer(a, "grade", "9"); E.record_answer(a, "exam_prep", "yes")
    assert E.next_question(b)["key"] == "grade" and stored(b) == {}
    E.record_answer(b, "grade", "12"); E.record_answer(b, "exam_prep", "no")
    assert E.next_question(a)["key"] == "exam_which" and E.next_question(b)["key"] == "study_goal"
    assert stored(a)["grade"]["value"] == "9"


def test_malformed_condition_in_db_does_not_crash_the_flow(database):
    db.get_db().question_nodes.update_one({"key": "exam_which"}, {"$set": {"show_if": {"garbage": True}}})
    sid = new_student()
    E.record_answer(sid, "grade", "9")
    r = E.record_answer(sid, "exam_prep", "yes")
    assert r["question"]["key"] == "exam_hours"                                            # exam_which fails closed
    with pytest.raises(E.NotEligible):
        E.record_answer(sid, "exam_which", "jee")


def test_tests_use_the_throwaway_database(database):
    assert database.name.startswith("alcovia_test_")
