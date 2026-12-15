"""Read-only data for the admin notification history (per student) and the global outbox, built from the REAL fields
written by services/notify.py + providers.py (idempotency_key, template_key, kind, recipient_role, channels[{channel,to}],
channel_idx, channel_used, status, attempts, attempt_log[], failure_reason, created_at, delivered_at, body) and the
`jobs` collection. Missing fields come back as None (the pages render '-'). Shared by the HTML pages and the JSON API."""

import re
from math import ceil

from bson import ObjectId

from ..core import timeutil
from ..db import get_db
from . import stage as stage_svc
from .notify import attention_items
from .settings import get_settings

PER_PAGE = 50
STATUSES = ("queued", "sending", "retrying", "delivered", "failed", "bounced")  # bounced only appears on ad-hoc provider rows
OPEN_JOB_STATUSES = ["pending", "running", "failed"]


def ist(dt) -> str | None:
    """Display an instant in IST (explicit Asia/Kolkata, independent of the server TZ); None for non-datetimes."""
    d = stage_svc._aware(dt)
    return timeutil.fmt_ist(d) if d else None


def _iso(dt) -> str | None:
    d = stage_svc._aware(dt)
    return d.isoformat() if d else None


def _final(row: dict) -> tuple[str | None, str | None]:
    """(final channel, recipient address) of a row: the channel that delivered, else where the chain currently is."""
    chain = row.get("channels") or []
    if row.get("channel_used"):
        used = next((c for c in chain if c["channel"] == row["channel_used"]), None)
        return row["channel_used"], (used or {}).get("to")
    idx = row.get("channel_idx") or 0
    if chain:
        step = chain[min(idx, len(chain) - 1)]
        return step.get("channel"), step.get("to")
    return row.get("channel"), row.get("recipient")  # ad-hoc provider row (no chain)


def notification_view(row: dict) -> dict:
    channel, to = _final(row)
    log = [
        {
            "attempt": e.get("attempt"),
            "channel": e.get("channel"),
            "recipient": e.get("recipient"),
            "status": e.get("status"),
            "reason": e.get("reason"),
            "kind": e.get("kind"),
            "at": _iso(e.get("at")),
            "at_ist": ist(e.get("at")),
        }
        for e in row.get("attempt_log") or []
    ]
    reason = row.get("failure_reason") or next((e["reason"] for e in reversed(log) if e["reason"]), None) if row.get("status") in ("failed", "bounced") else None
    return {
        "id": str(row["_id"]),
        "idempotency_key": row.get("idempotency_key"),
        "student_id": str(row["student_id"]) if row.get("student_id") else None,
        "created_at": _iso(row.get("created_at")),
        "created_at_ist": ist(row.get("created_at")),
        "kind": row.get("kind"),
        "template_key": row.get("template_key"),
        "recipient_role": row.get("recipient_role"),
        "recipient": to,
        "channel": channel,
        "status": row.get("status"),
        "attempts": row.get("attempts") or 0,
        "failure_reason": reason,
        "manual": bool(row.get("manual")),
        "had_problem": any(e["kind"] == "permanent" for e in log),
        "body": row.get("body"),
        "attempt_log": log,
    }


def _job_view(j: dict) -> dict:
    return {
        "type": j.get("type"),
        "dedupe_key": j.get("dedupe_key"),
        "status": j.get("status"),
        "run_at": _iso(j.get("run_at")),
        "run_at_ist": ist(j.get("run_at")),
        "attempts": j.get("attempts") or 0,
        "max_attempts": j.get("max_attempts"),
        "last_error": j.get("last_error"),
        "n": (j.get("payload") or {}).get("n"),
    }


def student_history(student_id: ObjectId, order: str = "asc") -> dict | None:
    """None if the student does not exist. Notifications oldest first (order=desc for newest first) + Upcoming jobs."""
    db = get_db()
    s = db.students.find_one({"_id": student_id})
    if s is None:
        return None
    cfg, now = get_settings(), timeutil.now()
    info = stage_svc.get_stage(s)
    cro = db.cros.find_one({"code": s.get("cro_id")}) or {}
    rows = list(db.notifications.find({"student_id": student_id}).sort([("created_at", 1 if order != "desc" else -1), ("_id", 1 if order != "desc" else -1)]))
    keys = [r["idempotency_key"] for r in rows if r.get("idempotency_key")]
    jobs = list(db.jobs.find({"status": {"$in": OPEN_JOB_STATUSES}, "$or": [{"payload.student_id": str(student_id)}, {"payload.idempotency_key": {"$in": keys}}]}).sort("run_at", 1))
    att = sorted({i["problem"] for i in attention_items(student_id)})
    facts = {f: _iso(s.get(f)) for f in ("link_sent_at", "form_completed_at", "app_link_sent_at", "first_app_login_at", "onboarding_completed_at")}
    summary = {
        "student_id": str(student_id),
        "student_name": s.get("student_name"),
        "student_phone": s.get("student_phone"),
        "parent_name": s.get("parent_name"),
        "parent_phone": s.get("parent_phone"),
        "parent_email": s.get("parent_email"),
        "source": s.get("source"),
        "cro_code": s.get("cro_id"),
        "cro_name": cro.get("name"),
        "paused": info.paused,
        "paused_at_ist": ist(s.get("paused_at")),
        "stage": info.stage,
        "stage_since": info.since.isoformat(),
        "stage_since_ist": ist(info.since),
        "stuck_for_seconds": int(info.stuck_for(now)),
        "inconsistent": info.inconsistent,
        "attention": att,
        "form_reminders": f"{s.get('form_reminders_sent') or 0}/{cfg['max_reminders']}",
        "install_reminders": f"{s.get('install_reminders_sent') or 0}/{cfg['max_reminders']}",
        "escalations": {k: {"at": _iso(v.get("at")), "at_ist": ist(v.get("at")), "reminders_sent": v.get("reminders_sent")} for k, v in (s.get("escalations") or {}).items()},
        "facts": facts,
        "facts_ist": {k: ist(s.get(k)) for k in facts},
        "created_at_ist": ist(s.get("created_at")),
    }
    from .admin_actions import list_actions, resend_plan

    summary["resend"] = resend_plan(s)
    from .engagement import summary as engagement_summary

    summary["engagement"] = engagement_summary(s)
    return {
        "student": summary,
        "actions": list_actions(student_id),
        "notifications": [notification_view(r) for r in rows],
        "upcoming": [_job_view(j) for j in jobs],
        "order": "desc" if order == "desc" else "asc",
        "now": now.isoformat(),
    }


def parse_outbox_params(raw: dict) -> dict:
    try:
        page = max(int(raw.get("page", 1)), 1)
    except (TypeError, ValueError):
        page = 1
    student = raw.get("student")
    return {
        "status": raw.get("status") if raw.get("status") in STATUSES else None,
        "channel": raw.get("channel") if raw.get("channel") in ("sms", "whatsapp", "email") else None,
        "template": (raw.get("template") or raw.get("kind") or "").strip()[:60] or None,
        "student": student if isinstance(student, str) and len(student) == 24 and ObjectId.is_valid(student) else None,
        "q": (raw.get("q") or "").strip()[:100],
        "page": page,
    }


def outbox_page(raw: dict | None = None) -> dict:
    """Newest first. Queries: count, find, one $in for the student names (constant per page)."""
    p = parse_outbox_params(raw or {})
    f: dict = {}
    if p["status"]:
        f["status"] = p["status"]
    if p["channel"]:  # "channel used or attempted"
        f["$or"] = [{"channel_used": p["channel"]}, {"attempt_log.channel": p["channel"]}, {"channel": p["channel"]}]
    if p["template"]:
        f["$and"] = f.get("$and", []) + [{"$or": [{"template_key": p["template"]}, {"kind": p["template"]}]}]
    if p["student"]:
        f["student_id"] = ObjectId(p["student"])
    if p["q"]:
        rx = {"$regex": re.escape(p["q"]), "$options": "i"}  # literal substring: metacharacters are escaped
        f["$and"] = f.get("$and", []) + [{"$or": [{"body": rx}, {"recipient": rx}, {"channels.to": rx}, {"attempt_log.recipient": rx}]}]
    col = get_db().notifications
    total = col.count_documents(f)
    pages = max(ceil(total / PER_PAGE), 1)
    page = min(p["page"], pages)
    rows = list(col.find(f).sort([("created_at", -1), ("_id", -1)]).skip((page - 1) * PER_PAGE).limit(PER_PAGE))
    ids = list({r["student_id"] for r in rows if r.get("student_id")})
    names = {s["_id"]: s.get("student_name") for s in get_db().students.find({"_id": {"$in": ids}}, {"student_name": 1})} if ids else {}
    out = []
    for r in rows:
        v = notification_view(r)
        v["student_name"] = names.get(r.get("student_id"))
        out.append(v)
    return {"notifications": out, "total": total, "page": page, "pages": pages, "per_page": PER_PAGE, "filters": p}
