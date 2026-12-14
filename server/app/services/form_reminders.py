"""Form reminders (stage 3): after the onboarding link goes out, remind the parent (SMS->WhatsApp + email) and
the CRO every `reminder_interval_hours`, until the form is submitted, the student is paused, or `max_reminders` is hit.

Job `form_reminder`, dedupe key form_reminder:<student_id>:<n>; reminder n only runs when `form_reminders_sent == n-1`.
- Every run_at goes through quiet_hours.next_allowed_time (due at night -> pushed to quiet_end, never skipped).
- The next reminder is scheduled from the ACTUAL send time (a late worker doesn't cause a burst), with the settings
  read at that moment: a settings change only affects reminders scheduled after it.
- Idempotent: outbox keys form-reminder:<sid>:<n>:parent:phone|parent:email|cro; the counter moves n-1 -> n with a
  guarded update, so a re-run (crash, duplicate lease) neither resends nor double counts.
- Link: the URL already sent is reused (read back from the outbox). Only if that link is expired/invalid is a fresh
  one issued (and from then on it is the newest one in the outbox, so later reminders reuse it).
- Paused: the job ends WITHOUT sending and does NOT reschedule; `form_reminder_skipped_n` records what was due.
  Task 27's resume calls schedule_next_form_reminder(student_id) to re-arm it.
- Max reached: the max-th reminder calls on_reminders_exhausted(student, "form") = the single CRO escalation
  (services/escalation.py, exactly-once). Nothing else is sent, and no further form reminders after escalating."""
from datetime import datetime, timedelta

from bson import ObjectId

from ..core import timeutil
from ..db import get_db
from ..workers import queue
from ..workers.registry import register
from .escalation import escalate
from .links import issue_link, resolve_link
from .notify import notify
from .onboarding_link import latest_sent_url
from .quiet_hours import next_allowed_time
from .settings import get_settings

JOB = "form_reminder"


def on_reminders_exhausted(student: dict, kind: str = "form") -> None:
    """After the max-th reminder: the single CRO escalation (exactly-once, see services/escalation.py). May be called again on re-runs."""
    escalate(student["_id"], kind)


def schedule_next_form_reminder(student_id, base: datetime | None = None) -> datetime | None:
    """Schedule (or re-arm) the next reminder at next_allowed_time(base + interval). Returns its run_at, or None if
    none is due (form done, or max reached). Safe to call repeatedly; also what task 27 calls on resume."""
    db = get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    cfg = get_settings()
    n = student.get("form_reminders_sent", 0) + 1
    if student.get("form_completed_at") or "form" in (student.get("escalations") or {}) or n > cfg["max_reminders"]:
        return None
    run_at = next_allowed_time((base or timeutil.now()) + timedelta(hours=cfg["reminder_interval_hours"]))
    key = f"{JOB}:{student_id}:{n}"
    if not queue.enqueue(JOB, key, run_at=run_at, payload={"student_id": str(student_id), "n": n}):
        # a job for this number exists; if it ended without sending (paused/failed) re-arm it, never touch a live one
        db.jobs.update_one({"dedupe_key": key, "status": {"$in": ["done", "failed"]}},
                           {"$set": {"status": "pending", "run_at": run_at, "attempts": 0}, "$unset": {"last_error": ""}})
    db.students.update_one({"_id": student_id}, {"$unset": {"form_reminder_skipped_n": ""}})
    return run_at


def _link_url(student_id) -> str:
    url = latest_sent_url(student_id)
    if url and resolve_link(url.rsplit("/", 1)[1]).status != "invalid":
        return url
    return issue_link(student_id).url                 # expired/replaced: the only case that issues a new token


def _send(student: dict, n: int, max_n: int) -> None:
    sid = student["_id"]
    variables = {"n": n, "max": max_n, "link": _link_url(sid)}
    if student.get("parent_phone"):
        notify(sid, "parent", "form_reminder", "link_reminder_parent", f"form-reminder:{sid}:{n}:parent:phone", channels=["sms", "whatsapp"], variables=variables)
    if student.get("parent_email"):
        notify(sid, "parent", "form_reminder", "link_reminder_parent", f"form-reminder:{sid}:{n}:parent:email", channels=["email"], variables=variables)
    notify(sid, "cro", "form_reminder_cro", "link_reminder_cro", f"form-reminder:{sid}:{n}:cro", variables=variables)


def run_form_reminder(student_id, n: int) -> str:
    """One reminder job. Returns what happened (useful in tests/logs)."""
    db = get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    if student.get("form_completed_at"):
        return "form_completed"
    if "form" in (student.get("escalations") or {}):
        return "escalated"                          # escalated once: no more form reminders, even if max_reminders is raised later
    if student.get("paused"):
        db.students.update_one({"_id": student_id}, {"$set": {"form_reminder_skipped_n": n}})
        return "paused"
    max_n = get_settings()["max_reminders"]
    sent = student.get("form_reminders_sent", 0)
    if n > max_n:                                   # max_reminders lowered below what was already sent
        on_reminders_exhausted(student, "form")
        return "max_reached"
    if sent < n - 1:
        return "out_of_order"                       # an earlier reminder hasn't been counted: never skip ahead
    sent_at = timeutil.now()
    if sent == n - 1:
        _send(student, n, max_n)
        db.students.update_one({"_id": student_id, "form_reminders_sent": {"$in": [0, None] if n == 1 else [n - 1]}},  # None = field not set yet
                               {"$set": {"form_reminders_sent": n, "last_form_reminder_at": sent_at}})
    else:
        sent_at = student.get("last_form_reminder_at") or sent_at
    # sent >= n here means a crashed earlier run already sent + counted n: only the follow-up is (re)done
    if n >= max_n:
        on_reminders_exhausted(db.students.find_one({"_id": student_id}), "form")
        return "exhausted"
    schedule_next_form_reminder(student_id, base=sent_at)
    return "sent"


@register(JOB)
def _handler(job: dict):
    run_form_reminder(ObjectId(job["payload"]["student_id"]), job["payload"]["n"])
