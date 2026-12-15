"""Rule-based next-question engine over the data-driven tree (services/question_tree.py). NO LLM here: branching is
deterministic, so a student can never be shown something that contradicts what they answered. (The LLM, task 22, may only
rephrase the TEXT of the question chosen here; it never chooses, skips or reorders.)

Decision model
- Nodes are walked in `order`. A node is ELIGIBLE when show_if is absent/true AND exclude_if is absent/false, evaluated
  against the EFFECTIVE answers of the nodes before it.
- Contradiction guard = effective answers: an answer counts only if its question is (still) eligible given the
  effective answers before it. Computed in one ordered pass, so a chain of dependants collapses transitively (exam_prep
  yes->no drops exam_which and, via it, anything that depended on exam_which). Ignored rows are NOT deleted: they stay in
  `answers` and count again if the student flips back.
- Condition semantics: eq/ne/in/not_in need an answer (an unanswered question makes them false; only `not_answered` is
  true for it). For multi_choice (a list), eq/ne mean "the list contains the value" / "does not contain it", in means
  "any selected value is in the list", not_in means "none is". Unknown keys or malformed conditions FAIL CLOSED: the node
  is not eligible and a warning is logged; the flow never crashes.
- Completion: when no eligible unanswered question remains, students.onboarding_completed_at is set ONCE (guarded). It is
  monotonic: it is never unset if questions become eligible later (admin edits, answer flips).
- The student must have logged in to the app (first_app_login_at) before any of this."""
import logging
import math

from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db
from . import question_tree as qt

log = logging.getLogger("alcovia.questions")
TEXT_MAX = 1000


class QuestionError(ValueError):
    """Base class; the API layer (task 22) maps the subclasses to HTTP codes."""


class LoginRequired(QuestionError): ...          # 403
class UnknownQuestion(QuestionError): ...        # 404
class NotEligible(QuestionError): ...            # 409
class InvalidAnswer(QuestionError): ...          # 422


# ---------- pure core ----------
def _leaf(cond: dict, eff: dict, keys: set):
    q, op = cond["q"], cond["op"]
    if q not in keys or op not in qt.OPS:
        raise ValueError(f"bad condition {cond!r}")
    if op == "answered":
        return q in eff
    if op == "not_answered":
        return q not in eff
    if q not in eff:
        return False
    ans, val = eff[q], cond.get("value")
    chosen = ans if isinstance(ans, list) else [ans]
    if op in ("eq", "ne"):
        if not isinstance(val, str):
            raise ValueError(f"bad condition {cond!r}")
        return (val in chosen) == (op == "eq")
    if not isinstance(val, list):
        raise ValueError(f"bad condition {cond!r}")
    return any(c in val for c in chosen) == (op == "in")


def evaluate(cond, eff: dict, keys: set, depth: int = 0) -> bool:
    """True/False for a stored condition; raises ValueError if it is malformed (callers fail closed)."""
    if depth > qt.MAX_DEPTH or not isinstance(cond, dict) or not cond:
        raise ValueError(f"bad condition {cond!r}")
    if "q" in cond:
        return _leaf(cond, eff, keys)
    if len(cond) != 1:
        raise ValueError(f"bad condition {cond!r}")
    (k, sub), = cond.items()
    if k in ("all", "any"):
        if not isinstance(sub, list) or not sub:
            raise ValueError(f"bad condition {cond!r}")
        results = [evaluate(s, eff, keys, depth + 1) for s in sub]
        return all(results) if k == "all" else any(results)
    if k == "not":
        return not evaluate(sub, eff, keys, depth + 1)
    raise ValueError(f"bad condition {cond!r}")


def is_eligible(node: dict, eff: dict, keys: set) -> bool:
    try:
        if node.get("show_if") is not None and not evaluate(node["show_if"], eff, keys):
            return False
        if node.get("exclude_if") is not None and evaluate(node["exclude_if"], eff, keys):
            return False
        return True
    except (ValueError, KeyError, TypeError) as e:
        log.warning("question %r has a malformed condition, treating it as not eligible: %s", node.get("key"), e)
        return False


def analyse(nodes: list[dict], answers: dict) -> dict:
    """One ordered pass over the ACTIVE nodes. `answers` = {question_key: stored value} (everything stored).
    Returns {eligible: set of eligible keys, effective: {key: value}, ignored: [keys with a stored but unused answer],
    next: first eligible unanswered node or None}."""
    active = sorted((n for n in nodes if n.get("active", True)), key=lambda n: n["order"])
    keys = {n["key"] for n in active}
    eff, eligible, nxt = {}, set(), None
    for n in active:
        if not is_eligible(n, eff, keys):
            continue
        eligible.add(n["key"])
        if n["key"] in answers:
            eff[n["key"]] = answers[n["key"]]
        elif nxt is None:
            nxt = n
    ignored = sorted(k for k in answers if k not in eff)
    return {"eligible": eligible, "effective": eff, "ignored": ignored, "next": nxt}


def next_question_from(nodes: list[dict], answers: dict) -> dict:
    """Pure: {done, question, effective, answered_count, ignored}. Same inputs -> same output, whatever the input order."""
    a = analyse(nodes, answers)
    return {"done": a["next"] is None, "question": a["next"], "effective": a["effective"],
            "answered_count": len(a["effective"]), "ignored": a["ignored"]}


def visible_questions(nodes: list[dict], answers: dict) -> list[dict]:
    """The effective answered questions in order (what the app shows as 'your answers') followed by the next one."""
    a = analyse(nodes, answers)
    out = [{"key": n["key"], "text": n["text"], "type": n["type"], "answer": a["effective"][n["key"]]}
           for n in sorted(nodes, key=lambda n: n["order"]) if n["key"] in a["effective"]]
    return out


def validate_value(node: dict, value):
    """Return the value to store (text is trimmed) or raise InvalidAnswer."""
    t, allowed = node["type"], {o["value"] for o in node.get("options", [])}
    if t == "single_choice":
        if not isinstance(value, str) or value not in allowed:
            raise InvalidAnswer(f"{node['key']}: pick one of {sorted(allowed)}")
        return value
    if t == "multi_choice":
        if not isinstance(value, list) or not value:
            raise InvalidAnswer(f"{node['key']}: pick at least one option (a list)")
        if not all(isinstance(v, str) and v in allowed for v in value):
            raise InvalidAnswer(f"{node['key']}: every choice must be one of {sorted(allowed)}")
        if len(set(value)) != len(value):
            raise InvalidAnswer(f"{node['key']}: duplicate choices")
        return list(value)
    if not isinstance(value, str) or isinstance(value, bool) or (isinstance(value, float) and math.isnan(value)):
        raise InvalidAnswer(f"{node['key']}: text expected")
    v = value.strip()
    if not 1 <= len(v) <= TEXT_MAX:
        raise InvalidAnswer(f"{node['key']}: text must be 1-{TEXT_MAX} characters")
    return v


# ---------- DB-backed ----------
def _student(student_id) -> dict:
    s = get_db().students.find_one({"_id": student_id}, {"first_app_login_at": 1, "onboarding_completed_at": 1})
    if s is None:
        raise LookupError(f"Student {student_id} not found")
    if not s.get("first_app_login_at"):
        raise LoginRequired("the student has not logged in to the app yet")
    return s


def _load(student_id):
    nodes = qt.list_nodes()
    answers = {a["question_key"]: a["value"] for a in get_db().answers.find({"student_id": student_id})}
    return nodes, answers


def _complete_once(student_id) -> None:
    """Guarded: only the first completion writes; never unset afterwards (monotonic)."""
    get_db().students.update_one({"_id": student_id, "onboarding_completed_at": {"$in": [None]}},
                                 {"$set": {"onboarding_completed_at": timeutil.now()}})


def progress(student_id) -> dict:
    """Same as next_question_from plus the completion side effect (an empty tree completes onboarding too)."""
    _student(student_id)
    nodes, answers = _load(student_id)
    res = next_question_from(nodes, answers)
    if res["done"]:
        _complete_once(student_id)
    res["onboarded"] = bool(get_db().students.find_one({"_id": student_id}, {"onboarding_completed_at": 1}).get("onboarding_completed_at"))
    return res


def next_question(student_id) -> dict | None:
    """The next question node to ask, or None when done."""
    return progress(student_id)["question"]


def record_answer(student_id, question_key: str, value) -> dict:
    """Validate and store one answer (idempotent upsert), then return progress() (incl. the next question)."""
    _student(student_id)
    nodes, answers = _load(student_id)
    node = next((n for n in nodes if n["key"] == question_key), None)
    if node is None or not node.get("active", True):
        raise UnknownQuestion(f"unknown or inactive question {question_key!r}")
    if question_key not in analyse(nodes, answers)["eligible"]:
        raise NotEligible(f"{question_key!r} does not apply given the earlier answers")
    stored = validate_value(node, value)
    if answers.get(question_key) != stored or question_key not in answers:
        t = timeutil.now()
        flt = {"student_id": student_id, "question_key": question_key}
        upd = {"$set": {"value": stored, "updated_at": t}, "$setOnInsert": {"created_at": t}}
        try:
            get_db().answers.update_one(flt, upd, upsert=True)
        except DuplicateKeyError:                      # two first answers raced: the second becomes a plain update
            get_db().answers.update_one(flt, upd, upsert=True)
    return progress(student_id)
