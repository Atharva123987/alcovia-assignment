"""Per-student admin actions: pause / resume automation and manual resend of the current step.

Pause: `students.paused = true` (+ paused_at, paused_by) by ONE guarded update, so a double pause is a no-op. It cancels no
jobs: a reminder job that fires while paused ends WITHOUT sending and does not reschedule (services/reminders.py).
It does not touch first messages already queued (link / APK link are not pause-aware, tasks 10/16).
Resume: clears `paused` (guarded), then re-arms the ONE next reminder per kind through next_allowed_time(now + interval):
so reminders missed while paused are never sent as a burst; only the next one goes out (counter +1). schedule_next
returns nothing when the form/login is done, the kind is escalated, or max is reached, and we only try a kind whose
first message was actually sent (link_sent_at / app_link_sent_at).
Resend (an explicit override): by DERIVED stage, Triggered/Link sent -> a NEW onboarding link (older ones invalidated) to the
parent's phone + email; Form completed/App link sent -> the APK link to the parent (+ student if a number is on file);
Installed/Onboarded -> nothing to resend (no fitting template). Rows carry manual/manual_by, keys
`...:manual:<click_token>:...`, go through notify() (retry, fallback, visible failures), immediately (no quiet hours), even
when paused (does not unpause). Counters, escalation facts and normal reminder jobs are untouched.
Every action is logged in `admin_actions` (student_id, action, at, detail, click_token); a resend's click token comes from
the rendered page and is unique, so two submits of the same render send once."""

import re
import secrets

from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db
from . import stage as stage_svc
from .form_reminders import schedule_next_form_reminder
from .install_reminders import schedule_next_install_reminder
from .links import issue_link, ttl_hours
from .notify import notify
from .settings import get_settings

TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MANUAL = {"manual": True, "manual_by": "admin"}
NOTHING = "Nothing to resend for this stage"


class ActionError(Exception):
    pass


def new_click_token() -> str:
    return secrets.token_urlsafe(12)


def _student(student_id) -> dict:
    s = get_db().students.find_one({"_id": student_id})
    if s is None:
        raise LookupError(f"Student {student_id} not found")
    return s


def log_action(student_id, action: str, detail: str, click_token: str | None = None) -> None:
    doc = {"student_id": student_id, "action": action, "detail": detail, "by": "admin", "at": timeutil.now()}
    if click_token:
        doc["click_token"] = click_token
    get_db().admin_actions.insert_one(doc)


def list_actions(student_id, limit: int = 50) -> list[dict]:
    from .history import ist

    rows = get_db().admin_actions.find({"student_id": student_id}).sort([("at", -1), ("_id", -1)]).limit(limit)
    return [{"action": r["action"], "detail": r.get("detail") or "", "at": r["at"].isoformat(), "at_ist": ist(r["at"]), "by": r.get("by") or "admin"} for r in rows]


def pause(student_id) -> dict:
    _student(student_id)
    r = get_db().students.update_one({"_id": student_id, "paused": {"$ne": True}}, {"$set": {"paused": True, "paused_at": timeutil.now(), "paused_by": "admin"}})
    if not r.modified_count:
        return {"changed": False, "paused": True, "message": "Already paused: nothing changed"}
    log_action(student_id, "pause", "automation paused: reminders and nudges stop sending")
    return {"changed": True, "paused": True, "message": "Paused: reminders and nudges will not send until you resume"}


def resume(student_id) -> dict:
    s = _student(student_id)
    r = get_db().students.update_one({"_id": student_id, "paused": True}, {"$set": {"paused": False, "resumed_at": timeutil.now()}})
    if not r.modified_count:
        return {"changed": False, "paused": bool(s.get("paused")), "scheduled": {}, "message": "Not paused: nothing changed"}
    s = _student(student_id)
    scheduled = {}
    if s.get("link_sent_at"):
        at = schedule_next_form_reminder(student_id)
        if at:
            scheduled["form"] = at
    if s.get("app_link_sent_at"):
        at = schedule_next_install_reminder(student_id)
        if at:
            scheduled["install"] = at
    from .history import ist

    detail = "resumed; next reminder: " + (", ".join(f"{k} at {ist(v)}" for k, v in scheduled.items()) or "none due")
    log_action(student_id, "resume", detail)
    return {
        "changed": True,
        "paused": False,
        "scheduled": {k: v.isoformat() for k, v in scheduled.items()},
        "message": "Resumed: " + ("next reminder " + ", ".join(f"({k}) {ist(v)}" for k, v in scheduled.items()) if scheduled else "no reminder is due"),
    }


def resend_plan(student: dict) -> dict:
    """What the button will do for this student's current derived stage."""
    name = stage_svc.get_stage(student).stage
    if name in ("Triggered", "Link sent"):
        return {"step": "link", "stage": name, "label": "Resend onboarding link (issues a new link, the old one stops working)"}
    if name in ("Form completed", "App link sent"):
        return {"step": "apk", "stage": name, "label": "Resend app (APK) link"}
    return {"step": None, "stage": name, "label": NOTHING}


def resend(student_id, click_token: str | None = None) -> dict:
    s = _student(student_id)
    plan = resend_plan(s)
    if plan["step"] is None:
        return {"changed": False, "sent": 0, "step": None, "message": f"{NOTHING} ({plan['stage']})"}
    tok = click_token or new_click_token()
    if not TOKEN.fullmatch(tok):
        raise ActionError("Invalid click token")
    if plan["step"] == "link" and not (s.get("parent_phone") or s.get("parent_email")):
        raise ActionError("This student has no parent phone or email to send to")
    db = get_db()
    try:  # claim the click first: a second submit of the same page stops here
        db.admin_actions.insert_one({"student_id": student_id, "action": "resend", "detail": f"resend {plan['step']} (queuing)", "by": "admin", "at": timeutil.now(), "click_token": tok})
    except DuplicateKeyError:
        return {"changed": False, "sent": 0, "step": plan["step"], "message": "Already resent: that click was handled once. Reload the page to resend again"}
    try:
        n = _send_link(s, tok) if plan["step"] == "link" else _send_apk(s, tok)
    except Exception:
        db.admin_actions.delete_one({"click_token": tok})  # nothing (or only idempotent keys) queued: allow a retry
        raise
    db.admin_actions.update_one({"click_token": tok}, {"$set": {"detail": f"resent current step ({plan['step']}): {n} message(s) queued"}})
    return {"changed": True, "sent": n, "step": plan["step"], "message": f"Resent: {n} message(s) queued"}


def _send_link(s: dict, tok: str) -> int:
    sid = s["_id"]
    url = issue_link(sid).url  # a NEW token: invalidates every older link
    variables = {"link": url, "ttl_hours": ttl_hours()}
    n = 0
    for field, channels, suffix in (("parent_phone", ["sms", "whatsapp"], "phone"), ("parent_email", ["email"], "email")):
        if s.get(field):
            notify(sid, "parent", "onboarding_link", "link", f"onboard-link:{sid}:manual:{tok}:parent:{suffix}", channels=channels, variables=variables, extra=MANUAL)
            n += 1
    return n


def _send_apk(s: dict, tok: str) -> int:
    sid = s["_id"]
    variables = {"apk_url": get_settings()["apk_url"]}
    n = 0
    if s.get("parent_phone") or s.get("parent_email"):
        notify(
            sid,
            "parent",
            "app_link_parent",
            "apk_parent",
            f"app-link:{sid}:manual:{tok}:parent",
            channels=["sms", "whatsapp"] if s.get("parent_phone") else ["email"],
            variables=variables,
            extra=MANUAL,
        )
        n += 1
    if s.get("student_phone"):
        notify(sid, "student", "app_link_student", "apk_student", f"app-link:{sid}:manual:{tok}:student", channels=["sms", "whatsapp"], variables=variables, extra=MANUAL)
        n += 1
    if not n:
        raise ActionError("This student has no parent or student contact to send to")
    return n
