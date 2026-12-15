"""The adaptive-question tree as DATA (collection `question_nodes`). Evaluating it is the engine's job (task 21).

Node: {key (unique slug), text, type: single_choice|multi_choice|text, options: [{value,label}] (choice types only),
       show_if, exclude_if (optional conditions on PRIOR answers), order (unique int), active, created_at, updated_at}
A node is asked when show_if is absent/true and exclude_if is absent/false.

Condition language (plain JSON, no code is ever evaluated):
  leaf:  {"q": "<key>", "op": "eq|ne|in|not_in|answered|not_answered", "value": ...}   (answered/not_answered take no value;
         in/not_in take a non-empty list; eq/ne a single value)
  combinators: {"all": [cond, ...]}, {"any": [cond, ...]}, {"not": cond}   (exactly one key per object)
Rules: a condition may only reference EXISTING questions with a LOWER `order` (so no forward refs, self refs or cycles);
for choice questions, referenced values must be among that question's option values."""

import re

from pymongo import UpdateOne

from ..core import timeutil


def get_db():  # lazy: db.seed imports this module (avoids a circular import)
    from ..db import get_db as _get

    return _get()


TYPES = ("single_choice", "multi_choice", "text")
CHOICE = ("single_choice", "multi_choice")
OPS = ("eq", "ne", "in", "not_in", "answered", "not_answered")
SLUG = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_DEPTH = 6


class TreeError(ValueError):
    """A node or tree is invalid, or an operation would break it. The message says why (shown in the admin editor)."""


def _fail(msg):
    raise TreeError(msg)


def condition_refs(cond) -> list[tuple[str, list]]:
    """[(question key, [values it compares against])] for every leaf; assumes a structurally valid condition."""
    if "q" in cond:
        v = cond.get("value")
        return [(cond["q"], v if isinstance(v, list) else ([] if "value" not in cond else [v]))]
    out = []
    for sub in cond.get("all", cond.get("any", [])) if ("all" in cond or "any" in cond) else [cond["not"]]:
        out += condition_refs(sub)
    return out


def _check_condition(cond, by_key: dict, order: int, where: str, depth=0):
    if depth > MAX_DEPTH:
        _fail(f"{where}: condition nested deeper than {MAX_DEPTH}")
    if not isinstance(cond, dict) or len(cond) == 0:
        _fail(f"{where}: a condition must be a non-empty object")
    if "q" in cond:
        if set(cond) - {"q", "op", "value"}:
            _fail(f"{where}: unknown field in condition {sorted(set(cond) - {'q', 'op', 'value'})}")
        q, op = cond["q"], cond.get("op")
        if op not in OPS:
            _fail(f"{where}: unknown op {op!r} (use {', '.join(OPS)})")
        if not isinstance(q, str) or q not in by_key:
            _fail(f"{where}: refers to unknown question {q!r}")
        if by_key[q]["order"] >= order:
            _fail(f"{where}: {q!r} must come EARLIER in order (no forward or self references)")
        target = by_key[q]
        if op in ("answered", "not_answered"):
            if "value" in cond:
                _fail(f"{where}: op {op} takes no value")
            return
        if "value" not in cond:
            _fail(f"{where}: op {op} needs a value")
        v = cond["value"]
        vals = v if op in ("in", "not_in") else [v]
        if op in ("in", "not_in") and (not isinstance(v, list) or not v):
            _fail(f"{where}: op {op} needs a non-empty list")
        if not all(isinstance(x, str) and x for x in vals):
            _fail(f"{where}: values must be non-empty strings")
        if target["type"] in CHOICE:
            allowed = {o["value"] for o in target.get("options", [])}
            bad = [x for x in vals if x not in allowed]
            if bad:
                _fail(f"{where}: {bad} not among the options of {q!r}")
        return
    if len(cond) != 1:
        _fail(f"{where}: a combinator object has exactly one of all/any/not")
    ((k, sub),) = cond.items()
    if k in ("all", "any"):
        if not isinstance(sub, list) or not sub:
            _fail(f"{where}: {k} needs a non-empty list")
        for s in sub:
            _check_condition(s, by_key, order, where, depth + 1)
    elif k == "not":
        _check_condition(sub, by_key, order, where, depth + 1)
    else:
        _fail(f"{where}: unknown condition key {k!r}")


def _check_shape(doc) -> None:
    if not isinstance(doc, dict):
        _fail("node must be an object")
    key = doc.get("key")
    if not isinstance(key, str) or not SLUG.match(key):
        _fail("key must be a slug: lowercase letters, digits, underscores, starting with a letter (max 40)")
    where = f"question {key!r}"
    text = doc.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 300:
        _fail(f"{where}: text must be 1-300 characters")
    if doc.get("type") not in TYPES:
        _fail(f"{where}: type must be one of {', '.join(TYPES)}")
    if not isinstance(doc.get("order"), int) or isinstance(doc.get("order"), bool) or doc["order"] < 0:
        _fail(f"{where}: order must be a whole number >= 0")
    if not isinstance(doc.get("active", True), bool):
        _fail(f"{where}: active must be true or false")
    opts = doc.get("options") or []
    if doc["type"] in CHOICE:
        if len(opts) < 2:
            _fail(f"{where}: a choice question needs at least 2 options")
        seen = set()
        for o in opts:
            if not isinstance(o, dict) or set(o) != {"value", "label"} or not all(isinstance(o[f], str) and o[f].strip() for f in o):
                _fail(f"{where}: each option is {{value,label}} with non-empty strings")
            if o["value"] in seen:
                _fail(f"{where}: duplicate option value {o['value']!r}")
            seen.add(o["value"])
    elif opts:
        _fail(f"{where}: a text question has no options")
    for f in ("show_if", "exclude_if"):
        if doc.get(f) is not None and not isinstance(doc[f], dict):
            _fail(f"{where}: {f} must be an object or null")


def validate_node(doc: dict, others: list[dict] | None = None) -> None:
    """Strict check of one node against the OTHER nodes of the tree (a node with the same key in `others` is ignored)."""
    _check_shape(doc)
    by_key = {n["key"]: n for n in (others or []) if n["key"] != doc["key"]}
    for f in ("show_if", "exclude_if"):
        if doc.get(f) is not None:
            _check_condition(doc[f], by_key, doc["order"], f"question {doc['key']!r} {f}")


def validate_tree(nodes: list[dict]) -> None:
    """Whole-tree check: unique keys, unique orders, every node valid, no dangling refs, no cycles."""
    keys, orders = set(), set()
    for n in nodes:
        _check_shape(n)
        if n["key"] in keys:
            _fail(f"duplicate key {n['key']!r}")
        if n["order"] in orders:
            _fail(f"duplicate order {n['order']} (question {n['key']!r})")
        keys.add(n["key"])
        orders.add(n["order"])
    by_key = {n["key"]: n for n in nodes}
    deps = {}
    for n in nodes:
        deps[n["key"]] = set()
        for f in ("show_if", "exclude_if"):
            if n.get(f) is not None:
                _check_condition(n[f], by_key, n["order"], f"question {n['key']!r} {f}")
                deps[n["key"]] |= {q for q, _ in condition_refs(n[f])}
    state = {}

    def visit(k, path):  # defence in depth: the order rule already rules cycles out
        if state.get(k) == 1:
            _fail("cycle: " + " -> ".join(path + [k]))
        if state.get(k) == 2:
            return
        state[k] = 1
        for d in deps[k]:
            visit(d, path + [k])
        state[k] = 2

    for k in deps:
        visit(k, [])


def list_nodes(include_inactive: bool = True) -> list[dict]:
    q = {} if include_inactive else {"active": True}
    return list(get_db().question_nodes.find(q).sort("order", 1))


def referenced_by(key: str, nodes: list[dict] | None = None) -> list[str]:
    nodes = list_nodes() if nodes is None else nodes
    return [n["key"] for n in nodes if n["key"] != key and any(q == key for f in ("show_if", "exclude_if") if n.get(f) for q, _ in condition_refs(n[f]))]


def upsert_node(doc: dict) -> dict:
    """Create or edit a question by key. Validates the WHOLE resulting tree (so changing an order/option cannot break a
    dependent question). Answers are never touched: they are keyed by question key in `answers`."""
    _check_shape(doc)
    clean = {k: doc[k] for k in ("key", "text", "type", "order")}
    clean["options"] = doc.get("options") or []
    clean["show_if"] = doc.get("show_if")
    clean["exclude_if"] = doc.get("exclude_if")
    clean["active"] = doc.get("active", True)
    nodes = [n for n in list_nodes() if n["key"] != clean["key"]] + [clean]
    validate_tree(nodes)
    t = timeutil.now()
    col = get_db().question_nodes
    col.update_one({"key": clean["key"]}, {"$set": {**clean, "updated_at": t}, "$setOnInsert": {"created_at": t}}, upsert=True)
    return col.find_one({"key": clean["key"]})


def delete_node(key: str) -> bool:
    """Delete an unreferenced question (False if it does not exist). Existing answers stay in `answers`."""
    users = referenced_by(key)
    if users:
        _fail(f"cannot delete {key!r}: used in the conditions of {', '.join(users)}")
    return get_db().question_nodes.delete_one({"key": key}).deleted_count == 1


def move_node(key: str, direction: str) -> bool:
    """Swap `order` with the neighbouring question (up = earlier). The whole tree is validated BEFORE anything is
    written, so a move that would create a forward reference (e.g. a question above the one its condition uses) is
    rejected and nothing changes. Returns False if already first/last."""
    if direction not in ("up", "down"):
        _fail("direction must be up or down")
    nodes = list_nodes()
    i = next((n for n, x in enumerate(nodes) if x["key"] == key), None)
    if i is None:
        _fail(f"unknown question {key!r}")
    j = i - 1 if direction == "up" else i + 1
    if not 0 <= j < len(nodes):
        return False
    a, b = nodes[i], nodes[j]
    swapped = [dict(n) for n in nodes]
    swapped[i]["order"], swapped[j]["order"] = b["order"], a["order"]
    validate_tree(swapped)
    col, t = get_db().question_nodes, timeutil.now()
    col.bulk_write([UpdateOne({"key": a["key"]}, {"$set": {"order": b["order"], "updated_at": t}}), UpdateOne({"key": b["key"]}, {"$set": {"order": a["order"], "updated_at": t}})], ordered=True)
    return True


def answered_count(key: str) -> int:
    """How many students have a stored answer for this question (edits never delete them)."""
    return get_db().answers.count_documents({"question_key": key})


def _o(*pairs):
    return [{"value": v, "label": label} for v, label in pairs]


YES_NO = _o(("yes", "Yes"), ("no", "No"))
SEED_QUESTIONS = [
    {
        "key": "grade",
        "text": "Which grade is the student in?",
        "type": "single_choice",
        "order": 10,
        "options": _o(("8", "Grade 8"), ("9", "Grade 9"), ("10", "Grade 10"), ("11", "Grade 11"), ("12", "Grade 12")),
    },
    {"key": "exam_prep", "text": "Are you preparing for a competitive exam?", "type": "single_choice", "order": 20, "options": YES_NO},
    {
        "key": "exam_which",
        "text": "Which exam are you preparing for?",
        "type": "single_choice",
        "order": 30,
        "options": _o(("jee", "JEE"), ("neet", "NEET"), ("clat", "CLAT"), ("sat", "SAT"), ("other", "Other")),
        "show_if": {"all": [{"q": "exam_prep", "op": "eq", "value": "yes"}]},
    },
    {
        "key": "exam_hours",
        "text": "How many hours a week do you study for it?",
        "type": "single_choice",
        "order": 40,
        "options": _o(("lt5", "Less than 5"), ("5_10", "5 to 10"), ("10_20", "10 to 20"), ("gt20", "More than 20")),
        "show_if": {"all": [{"q": "exam_prep", "op": "eq", "value": "yes"}]},
    },
    {
        "key": "study_goal",
        "text": "What do you most want from studying right now?",
        "type": "single_choice",
        "order": 50,
        "options": _o(("grades", "Improve my grades"), ("skills", "Learn new skills"), ("project", "Build a project")),
        "show_if": {"all": [{"q": "exam_prep", "op": "eq", "value": "no"}]},
    },
    {
        "key": "interests",
        "text": "Which areas interest you?",
        "type": "multi_choice",
        "order": 60,
        "options": _o(("coding", "Coding"), ("design", "Design"), ("business", "Business"), ("science", "Science"), ("writing", "Writing")),
    },
    {"key": "business_idea", "text": "Do you have a business idea you want to launch?", "type": "single_choice", "order": 70, "options": YES_NO},
    {
        "key": "business_stage",
        "text": "How far along is the idea?",
        "type": "single_choice",
        "order": 80,
        "options": _o(("idea", "Just an idea"), ("prototype", "Prototype"), ("customers", "Has customers")),
        "show_if": {"all": [{"q": "business_idea", "op": "eq", "value": "yes"}]},
    },
    {
        "key": "mentor_pref",
        "text": "What kind of mentor would help most?",
        "type": "single_choice",
        "order": 90,
        "options": _o(("academic", "Academic"), ("career", "Career"), ("startup", "Startup"), ("none", "No mentor")),
    },
    {"key": "anything_else", "text": "Anything else you would like us to know?", "type": "text", "order": 100},
]


def seed_questions(db) -> None:
    """Insert missing seed questions by key ($setOnInsert): restarts never duplicate, admin edits are never overwritten."""
    t = timeutil.now()
    for q in SEED_QUESTIONS:
        doc = {"options": [], "show_if": None, "exclude_if": None, "active": True, **q}
        db.question_nodes.update_one({"key": q["key"]}, {"$setOnInsert": {**doc, "created_at": t, "updated_at": t}}, upsert=True)
