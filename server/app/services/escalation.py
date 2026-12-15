"""The single CRO escalation ("call the parent") once a parent has ignored `max_reminders` reminders.

Generic over `kind` ("form" now, "install" for task 18). Why max_reminders defaults to 6: at a 4h interval with
quiet hours (20:00-08:00) that is about 1.5-2 days of nudging, long enough for a normal busy parent to act, short
enough that the CRO phones while the lead is still warm.

Exactly-once: the CRO message goes through notify() with key `escalation:<sid>:<kind>` (idempotent, so retries,
re-runs and crashes never send a second one) and the FACT `students.escalations.<kind> = {at, reminders_sent}` is
written once with a guarded update AFTER the notify is queued. If notify fails to queue, the exception propagates
and the job queue retries the reminder job (so the escalation is never lost). The fact is data about what
happened (nothing says whether a person or the system triggered it, so a later manual resend can log itself).
Needs-attention (reason `parent_unresponsive`) is DERIVED from that fact for as long as the stage is unresolved
(see attention_items); there is no stored flag to drift. Once escalated for a kind, no further reminders of that
kind are sent (even if max_reminders is raised afterwards)."""

from datetime import timedelta

from ..core import timeutil
from ..db import get_db
from .notify import notify

KINDS = {  # kind -> template, the student field that means "resolved", where "stuck since" starts, reminder counter
    "form": {"template": "link_escalation_cro", "resolved": "form_completed_at", "since": "link_sent_at", "counter": "form_reminders_sent"},
    "install": {"template": "install_escalation_cro", "resolved": "first_app_login_at", "since": "app_link_sent_at", "counter": "install_reminders_sent"},
}


def humanize(td: timedelta) -> str:
    mins = max(int(td.total_seconds() // 60), 0)
    days, rest = divmod(mins, 1440)
    hours, minutes = divmod(rest, 60)
    parts = [f"{days} day{'s' * (days != 1)}"] if days else []
    if hours or days:
        parts.append(f"{hours} hour{'s' * (hours != 1)}")
    if not days:
        parts.append(f"{minutes} min")
    return " ".join(parts)


def escalate(student_id, kind: str) -> str:
    """Send the one escalation for (student, kind). Returns 'sent', 'already' or 'resolved'. Safe to call repeatedly."""
    if kind not in KINDS:
        raise ValueError(f"Unknown escalation kind '{kind}'")
    cfg, db = KINDS[kind], get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    if student.get(cfg["resolved"]):
        return "resolved"  # e.g. form submitted while the last reminder ran
    if kind in (student.get("escalations") or {}):
        return "already"
    sent = student.get(cfg["counter"], 0)
    since = student.get(cfg["since"]) or student["created_at"]
    notify(student_id, "cro", f"escalation_{kind}", cfg["template"], f"escalation:{student_id}:{kind}", variables={"max": sent, "stuck_for": humanize(timeutil.now() - since)})
    db.students.update_one({"_id": student_id, f"escalations.{kind}": {"$exists": False}}, {"$set": {f"escalations.{kind}": {"at": timeutil.now(), "reminders_sent": sent}}})
    return "sent"


def escalation_attention_items(student_id=None) -> list[dict]:
    """Escalated and still unresolved (cleared automatically when the parent finally acts)."""
    items = []
    for kind, cfg in KINDS.items():
        q = {f"escalations.{kind}": {"$exists": True}, cfg["resolved"]: None}
        if student_id is not None:
            q["_id"] = student_id
        for s in get_db().students.find(q).sort(f"escalations.{kind}.at", 1):
            items.append(
                {
                    "notification_id": None,
                    "student_id": s["_id"],
                    "idempotency_key": f"escalation:{s['_id']}:{kind}",
                    "problem": "parent_unresponsive",
                    "reasons": [kind],
                    "status": "escalated",
                    "kind": kind,
                    "since": s["escalations"][kind]["at"],
                }
            )
    return items
