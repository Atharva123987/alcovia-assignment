"""What the student app tells us. Install can't be observed server-side, so it is INFERRED from the first
authenticated login (`first_app_login_at`); the app may also ping `installed` when first opened (`first_app_open_at`).
Both are facts on the student plus one `app_events` row each (unique per student+type), written idempotently:
the FIRST call wins the guarded update, repeats and concurrent calls change nothing. No stage is stored (task 19
derives it) and nothing is enqueued here: install reminders (task 18) simply stop when `first_app_login_at` is set."""
from datetime import datetime

from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db


def _record(student_id, field: str, event_type: str, device: str | None) -> tuple[bool, dict]:
    """Set `field` once (guarded) and make sure its app_events row exists. Returns (was_first, student)."""
    db = get_db()
    t = timeutil.now()
    first = db.students.update_one({"_id": student_id, field: None}, {"$set": {field: t}}).modified_count == 1
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    at: datetime = student[field]
    try:
        db.app_events.update_one({"student_id": student_id, "type": event_type},   # also repairs a crash after the student update
                                 {"$setOnInsert": {"student_id": student_id, "type": event_type, "at": at, "device": device}}, upsert=True)
    except DuplicateKeyError:                                                       # a concurrent call inserted it first: fine
        pass
    return first, student


def record_first_login(student_id, device: str | None = None) -> dict:
    first, student = _record(student_id, "first_app_login_at", "first_login", device)
    return {"first_login": first, "onboarding_required": not student.get("onboarding_completed_at")}


def record_installed(student_id, device: str | None = None) -> dict:
    first, _ = _record(student_id, "first_app_open_at", "installed", device)
    return {"first_open": first}
