"""The admin pipeline view's data, shared by the HTML page (/admin) and the JSON endpoint so they cannot diverge.
Every row is DERIVED: the stage comes from services/stage.py (facts only), 'stuck' from the fast-forward clock, attention
from the existing derived helpers. Constant number of Mongo queries (students, attention x3, cros, settings), whatever the
number of students. Filtering/sorting/paging happen in Python after loading: fine for v1 (thousands of students); at real
scale this needs Mongo-side filtering (note for the README)."""

from collections import defaultdict
from math import ceil

from ..core import timeutil
from ..db import get_db
from . import stage as stage_svc
from .notify import attention_items
from .settings import get_settings

PER_PAGE = 50
SORTS = ("stuck", "created", "stage")
STAGE_NAMES = [n for n, _ in stage_svc.STAGES]
PROJECTION = stage_svc.PROJECTION | {"source": 1, "cro_id": 1, "form_reminders_sent": 1, "install_reminders_sent": 1}


def human_duration(seconds: float) -> str:
    s = max(int(seconds), 0)
    d, rest = divmod(s, 86400)
    h, rest = divmod(rest, 3600)
    m = rest // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m" if m else "<1m"


def parse_params(raw: dict) -> dict:
    """Never raises: bad values fall back to defaults. An unknown stage name is IGNORED (no filter), not an error."""
    stage = raw.get("stage")
    try:
        page = max(int(raw.get("page", 1)), 1)
    except (TypeError, ValueError):
        page = 1
    return {
        "stage": stage if stage in STAGE_NAMES else None,
        "attention": raw.get("attention") in ("1", "true", "on"),
        "stuck": raw.get("stuck") in ("1", "true", "on"),
        "q": (raw.get("q") or "").strip()[:100],
        "sort": raw.get("sort") if raw.get("sort") in SORTS else "stuck",
        "page": page,
    }


def _row(s, info, now, threshold, max_n, problems, cros):
    stuck = info.stuck_for(now)
    cro = cros.get(s.get("cro_id"))
    onboarded = info.stage == "Onboarded"
    return {
        "student_id": str(s["_id"]),
        "student_name": s.get("student_name"),
        "parent_name": s.get("parent_name"),
        "source": s.get("source"),
        "cro_code": s.get("cro_id"),
        "cro_name": cro,
        "stage": info.stage,
        "stage_index": info.index,
        "stage_since": info.since.isoformat(),
        "stuck_for_seconds": int(stuck),
        "stuck_for": None if onboarded else human_duration(stuck),
        "stuck": not onboarded and stuck > threshold,
        "paused": info.paused,
        "inconsistent": info.inconsistent,
        "attention": sorted(set(problems.get(s["_id"], []))),
        "form_reminders": f"{s.get('form_reminders_sent') or 0}/{max_n}",
        "install_reminders": f"{s.get('install_reminders_sent') or 0}/{max_n}",
        "created_at": (stage_svc._aware(s.get("created_at")) or info.since).isoformat(),
    }


def load_rows() -> dict:
    """Every student's derived row + the raw attention items (shared with services/attention.py). Constant queries."""
    cfg, now = get_settings(), timeutil.now()
    threshold, max_n = cfg["stuck_threshold_hours"] * 3600, cfg["max_reminders"]
    db = get_db()
    docs = list(db.students.find({}, PROJECTION))
    cros = {c["code"]: c.get("name") for c in db.cros.find({}, {"code": 1, "name": 1})}
    problems, items = defaultdict(list), attention_items()
    for item in items:
        problems[item["student_id"]].append(item["problem"])
    rows = [_row(s, info, now, threshold, max_n, problems, cros) for s, info in zip(docs, stage_svc.stages_for(docs), strict=True)]
    return {"rows": rows, "items": items, "max_n": max_n, "now": now, "threshold_hours": cfg["stuck_threshold_hours"]}


def build_pipeline(raw_params: dict | None = None) -> dict:
    p = parse_params(raw_params or {})
    loaded = load_rows()
    rows, max_n, now = loaded["rows"], loaded["max_n"], loaded["now"]
    counts = {n: 0 for n in STAGE_NAMES}
    for r in rows:
        counts[r["stage"]] += 1
    total_all = len(rows)
    if p["stage"]:
        rows = [r for r in rows if r["stage"] == p["stage"]]
    if p["attention"]:
        rows = [r for r in rows if r["attention"]]
    if p["stuck"]:
        rows = [r for r in rows if r["stuck"]]
    if p["q"]:
        needle = p["q"].lower()
        rows = [r for r in rows if needle in (r["student_name"] or "").lower() or needle in (r["parent_name"] or "").lower()]

    def onboarded_last(r):
        return r["stage"] == "Onboarded"

    if p["sort"] == "created":
        rows.sort(key=lambda r: r["created_at"], reverse=True)
    elif p["sort"] == "stage":
        rows.sort(key=lambda r: (r["stage_index"], -r["stuck_for_seconds"]))
    else:  # default: stuck longest first, Onboarded last
        rows.sort(key=lambda r: (onboarded_last(r), -r["stuck_for_seconds"]))
    total = len(rows)
    pages = max(ceil(total / PER_PAGE), 1)
    page = min(p["page"], pages)
    return {
        "students": rows[(page - 1) * PER_PAGE : page * PER_PAGE],
        "counts": counts,
        "total": total,
        "total_all": total_all,
        "page": page,
        "pages": pages,
        "per_page": PER_PAGE,
        "filters": p,
        "max_reminders": max_n,
        "now": now.isoformat(),
    }
