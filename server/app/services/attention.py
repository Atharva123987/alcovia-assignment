"""The needs-attention list: one row per (student, problem), ALL derived from data (no manual flags, so nothing drifts and
a fixed problem simply disappears). Sources:
  delivery_failed     a notification whose every channel failed (notify.attention_items)
  contact_problem     delivered only after a permanent failure: invalid phone, invalid/bounced email (same helper)
  parent_unresponsive escalated after max reminders and the stage is still unresolved (services/escalation.py)
  stuck               in a stage longer than `stuck_threshold_hours` (Onboarded never)
  job_failed          a background job that ran out of retries (so nothing fails silently, even outside notifications)
A student with several problems has one row per reason. Constant queries: students/cros/settings/attention (services/pipeline
.load_rows), failed jobs, and at most one lookup mapping failed notify jobs to their students."""

from datetime import datetime
from math import ceil

from ..db import get_db
from . import pipeline as pl
from .history import ist

PER_PAGE = 50
PROBLEMS = {
    "delivery_failed": "Message failed on every channel",
    "contact_problem": "Bad contact detail (delivered via fallback)",
    "parent_unresponsive": "Parent unresponsive, escalated",
    "stuck": "Stuck in stage",
    "job_failed": "Background job failed",
}
REASON_TEXT = {"invalid_number": "invalid phone number", "invalid_email": "invalid email address", "email_bounced": "email bounced", "missing_recipient": "no contact on file"}
KIND_TEXT = {"form": "the onboarding form", "install": "the app install"}


def _text(reasons):
    return ", ".join(REASON_TEXT.get(r, r) for r in reasons) or "unknown reason"


def build_attention(raw: dict | None = None) -> dict:
    raw = raw or {}
    reason = raw.get("reason") if raw.get("reason") in PROBLEMS else None
    try:
        page = max(int(raw.get("page", 1)), 1)
    except (TypeError, ValueError):
        page = 1
    loaded = pl.load_rows()
    by_student = {r["student_id"]: r for r in loaded["rows"]}
    db, out = get_db(), []

    def add(sid, problem, detail, at, key=None, **extra):
        s = by_student.get(str(sid)) or {}
        out.append(
            {
                "student_id": str(sid) if sid else None,
                "student_name": s.get("student_name"),
                "parent_name": s.get("parent_name"),
                "stage": s.get("stage"),
                "problem": problem,
                "label": PROBLEMS[problem],
                "detail": detail,
                "at": at.isoformat() if at else None,
                "at_ist": ist(at),
                "key": key,
                **extra,
            }
        )

    for it in loaded["items"]:
        who = f"{it.get('recipient_role') or 'recipient'} {', '.join(it.get('recipients') or []) or ''}".strip()
        if it["problem"] == "delivery_failed":
            add(it["student_id"], "delivery_failed", f"{it.get('template_key') or 'message'} to {who}: {_text(it['reasons'])}", it["at"], it["idempotency_key"])
        elif it["problem"] == "contact_problem":
            add(it["student_id"], "contact_problem", f"{who}: {_text(it['reasons'])} ({it.get('template_key') or 'message'})", it["at"], it["idempotency_key"])
        else:
            add(
                it["student_id"],
                "parent_unresponsive",
                f"No response from the parent about {KIND_TEXT.get(it.get('kind'), it.get('kind'))} after the reminders; CRO was asked to call",
                it.get("since"),
                it["idempotency_key"],
                kind=it.get("kind"),
            )
    for r in loaded["rows"]:
        if r["stuck"]:
            add(r["student_id"], "stuck", f"{r['stage']} for {r['stuck_for']}" + (" (paused)" if r["paused"] else ""), datetime.fromisoformat(r["stage_since"]))
    failed = list(db.jobs.find({"status": "failed"}))
    notify_keys = [j["payload"]["idempotency_key"] for j in failed if (j.get("payload") or {}).get("idempotency_key")]
    owner = (
        {n["idempotency_key"]: (n["student_id"], n["status"]) for n in db.notifications.find({"idempotency_key": {"$in": notify_keys}}, {"idempotency_key": 1, "student_id": 1, "status": 1})}
        if notify_keys
        else {}
    )
    for j in failed:
        pay = j.get("payload") or {}
        sid = pay.get("student_id")
        if pay.get("idempotency_key"):
            sid, st = owner.get(pay["idempotency_key"], (None, None))
            if st == "delivered":
                continue  # the work finished anyway
        add(sid, "job_failed", f"{j.get('type')} failed after {j.get('attempts', 0)} attempts: {j.get('last_error') or 'unknown error'}", j.get("updated_at") or j.get("run_at"), j.get("dedupe_key"))
    counts = {p: 0 for p in PROBLEMS}
    for r in out:
        counts[r["problem"]] += 1
    students = len({r["student_id"] for r in out if r["student_id"]})
    rows = [r for r in out if not reason or r["problem"] == reason]
    rows.sort(key=lambda r: r["at"] or "", reverse=True)
    pages = max(ceil(len(rows) / PER_PAGE), 1)
    page = min(page, pages)
    return {
        "items": rows[(page - 1) * PER_PAGE : page * PER_PAGE],
        "total": len(rows),
        "students": students,
        "counts": counts,
        "reason": reason,
        "page": page,
        "pages": pages,
        "per_page": PER_PAGE,
        "now": loaded["now"].isoformat(),
    }
