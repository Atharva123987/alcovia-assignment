"""Parent onboarding form (stage 2 -> 3 hand-off): validate, save, and trigger the APK message immediately.

submit_form is idempotent and crash-repairable:
- the ONE winning submit is a single guarded update (`form_completed_at: None` -> now) that also saves the values,
  so concurrent/double submits give exactly one winner and the first values are kept;
- everyone who gets here afterwards (loser, refresh, resubmit, a crash between the steps) just re-runs the two
  idempotent follow-ups: mark the link used, and make sure the `send_app_link` job exists (dedupe key).
The send_app_link handler itself is task 16."""

from ..core import timeutil
from ..db import get_db
from ..workers import queue
from .contacts import clean_phone
from .links import LinkResult, mark_used

APP_LINK_JOB = "send_app_link"
LANGUAGES = [
    ("", "No preference"),
    ("en", "English"),
    ("hi", "Hindi"),
    ("mr", "Marathi"),
    ("ta", "Tamil"),
    ("te", "Telugu"),
    ("bn", "Bengali"),
    ("gu", "Gujarati"),
    ("kn", "Kannada"),
    ("ml", "Malayalam"),
    ("pa", "Punjabi"),
]
LANGUAGE_CODES = {c for c, _ in LANGUAGES}
NAME_MAX, PHONE_MAX = 100, 20


def validate(form: dict) -> tuple[dict, dict]:
    """-> (clean values, errors). Values are what would be saved; errors is empty when the form is acceptable."""
    raw = {k: (form.get(k) or "").strip() for k in ("parent_name", "student_name", "student_phone", "preferred_language")}
    errors, v = {}, dict(raw)
    for k, label in (("parent_name", "Parent name"), ("student_name", "Student name")):
        if not raw[k]:
            errors[k] = f"{label} is required"
        elif len(raw[k]) > NAME_MAX:
            errors[k] = f"{label} is too long (max {NAME_MAX} characters)"
        elif any(ord(c) < 32 for c in raw[k]):
            errors[k] = f"{label} has invalid characters"
    if raw["student_phone"]:
        phone = clean_phone(raw["student_phone"]) if len(raw["student_phone"]) <= PHONE_MAX else None
        if phone is None:
            errors["student_phone"] = "Phone looks invalid (10-15 digits, optional +)"
        v["student_phone"] = phone
    else:
        v["student_phone"] = None
    if raw["preferred_language"] not in LANGUAGE_CODES:
        errors["preferred_language"] = "Please choose a language from the list"
    v["preferred_language"] = raw["preferred_language"] or None
    return v, errors


def ensure_app_link_job(student_id) -> bool:
    """Queue the APK message now (no polling). Deduped, so calling it again is a no-op."""
    return queue.enqueue(APP_LINK_JOB, f"{APP_LINK_JOB}:{student_id}", run_at=timeutil.now(), payload={"student_id": str(student_id)})


def finish(res: LinkResult) -> None:
    """The idempotent follow-ups for a completed form."""
    mark_used(res.link["_id"])
    ensure_app_link_job(res.student["_id"])


def submit_form(res: LinkResult, values: dict) -> tuple[bool, dict]:
    """Save a validated form for a valid link. Returns (was_first_submit, the student as stored)."""
    won = get_db().students.update_one({"_id": res.student["_id"], "form_completed_at": None}, {"$set": {**values, "form_completed_at": timeutil.now()}}).modified_count == 1
    finish(res)
    return won, get_db().students.find_one({"_id": res.student["_id"]})
