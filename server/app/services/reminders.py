"""The shared reminder engine for stage 3 (kind "form") and stage 4 (kind "install").

Same rules for both, only the data in KINDS differs. Every `kind` has its own job type, dedupe key
`<job>:<student_id>:<n>`, counter field and outbox keys `<prefix>:<sid>:<n>:<recipient>`:
- Reminder n only runs when `<counter> == n-1`; the counter moves n-1 -> n with a guarded update, so a re-run
  (crash, duplicate lease) neither resends nor double counts (outbox keys are idempotent too).
- Every run_at goes through quiet_hours.next_allowed_time (due at night -> pushed to quiet_end, never skipped);
  the next reminder is scheduled from the ACTUAL send time, with the settings read at that moment.
- Stops without sending when the student completed the stage (`resolved` fact), is escalated for this kind, or is
  paused. Paused jobs end WITHOUT rescheduling and record `<kind>_reminder_skipped_n`; resume (task 27) calls
  schedule_next(student_id, kind), which re-arms the finished job.
- After the max-th reminder (`max_reminders` setting, same for both kinds) on_reminders_exhausted escalates once
  (services/escalation.py) and no more reminders of that kind are sent.
- Form reminders re-send the link already sent (a fresh one only if it expired); install reminders carry apk_url."""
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

KINDS = {
    "form": {"job": "form_reminder", "prefix": "form-reminder", "resolved": "form_completed_at", "counter": "form_reminders_sent",
             "last": "last_form_reminder_at", "skipped": "form_reminder_skipped_n",
             "parent_template": "link_reminder_parent", "student_template": None, "cro_template": "link_reminder_cro"},
    "install": {"job": "install_reminder", "prefix": "install-reminder", "resolved": "first_app_login_at", "counter": "install_reminders_sent",
                "last": "last_install_reminder_at", "skipped": "install_reminder_skipped_n",
                "parent_template": "install_reminder_parent", "student_template": "install_reminder_student", "cro_template": "install_reminder_cro"},
}


def on_reminders_exhausted(student: dict, kind: str) -> None:
    """After the max-th reminder: the single CRO escalation (exactly-once). May be called again on re-runs."""
    escalate(student["_id"], kind)


def schedule_next(student_id, kind: str, base: datetime | None = None) -> datetime | None:
    """Schedule (or re-arm) the next reminder at next_allowed_time(base + interval). Returns its run_at, or None if
    none is due (stage done, escalated, or max reached). Safe to call repeatedly; also what task 27 calls on resume."""
    k, db = KINDS[kind], get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    cfg = get_settings()
    n = student.get(k["counter"], 0) + 1
    if student.get(k["resolved"]) or kind in (student.get("escalations") or {}) or n > cfg["max_reminders"]:
        return None
    run_at = next_allowed_time((base or timeutil.now()) + timedelta(hours=cfg["reminder_interval_hours"]))
    key = f"{k['job']}:{student_id}:{n}"
    if not queue.enqueue(k["job"], key, run_at=run_at, payload={"student_id": str(student_id), "n": n}):
        # a job for this number exists; if it ended without sending (paused/failed) re-arm it, never touch a live one
        db.jobs.update_one({"dedupe_key": key, "status": {"$in": ["done", "failed"]}},
                           {"$set": {"status": "pending", "run_at": run_at, "attempts": 0}, "$unset": {"last_error": ""}})
    db.students.update_one({"_id": student_id}, {"$unset": {k["skipped"]: ""}})
    return run_at


def _link_url(student_id) -> str:
    url = latest_sent_url(student_id)
    if url and resolve_link(url.rsplit("/", 1)[1]).status != "invalid":
        return url
    return issue_link(student_id).url                 # expired/replaced: the only case that issues a new token


def _send(student: dict, kind: str, n: int, max_n: int) -> None:
    k, sid = KINDS[kind], student["_id"]
    variables = {"n": n, "max": max_n}
    variables |= {"link": _link_url(sid)} if kind == "form" else {"apk_url": get_settings()["apk_url"]}
    base = f"{k['prefix']}:{sid}:{n}"
    if student.get("parent_phone"):
        notify(sid, "parent", f"{kind}_reminder", k["parent_template"], f"{base}:parent:phone", channels=["sms", "whatsapp"], variables=variables)
    if student.get("parent_email"):
        notify(sid, "parent", f"{kind}_reminder", k["parent_template"], f"{base}:parent:email", channels=["email"], variables=variables)
    if k["student_template"] and student.get("student_phone"):          # install only; no number -> no message, no error
        notify(sid, "student", f"{kind}_reminder_student", k["student_template"], f"{base}:student", channels=["sms", "whatsapp"], variables=variables)
    notify(sid, "cro", f"{kind}_reminder_cro", k["cro_template"], f"{base}:cro", variables=variables)


def run_reminder(student_id, kind: str, n: int) -> str:
    """One reminder job. Returns what happened (useful in tests/logs)."""
    k, db = KINDS[kind], get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    if student.get(k["resolved"]):
        return "completed"
    if kind in (student.get("escalations") or {}):
        return "escalated"                          # escalated once: no more reminders of this kind, even if max_reminders is raised
    if student.get("paused"):
        db.students.update_one({"_id": student_id}, {"$set": {k["skipped"]: n}})
        return "paused"
    max_n = get_settings()["max_reminders"]
    sent = student.get(k["counter"], 0)
    if n > max_n:                                   # max_reminders lowered below what was already sent
        on_reminders_exhausted(student, kind)
        return "max_reached"
    if sent < n - 1:
        return "out_of_order"                       # an earlier reminder hasn't been counted: never skip ahead
    sent_at = timeutil.now()
    if sent == n - 1:
        _send(student, kind, n, max_n)
        db.students.update_one({"_id": student_id, k["counter"]: {"$in": [0, None] if n == 1 else [n - 1]}},   # None = field not set yet
                               {"$set": {k["counter"]: n, k["last"]: sent_at}})
    else:
        sent_at = student.get(k["last"]) or sent_at
    # sent >= n here means a crashed earlier run already sent + counted n: only the follow-up is (re)done
    if n >= max_n:
        on_reminders_exhausted(db.students.find_one({"_id": student_id}), kind)
        return "exhausted"
    schedule_next(student_id, kind, base=sent_at)
    return "sent"


def _register(kind: str) -> None:
    @register(KINDS[kind]["job"])
    def _handler(job: dict):
        run_reminder(ObjectId(job["payload"]["student_id"]), kind, job["payload"]["n"])


for _kind in KINDS:
    _register(_kind)
