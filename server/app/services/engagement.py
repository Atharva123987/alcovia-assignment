"""Study-log facts (collection `engagement_events`, type `study_log`): ONE row per student per IST day, enforced by a unique
index. The SERVER picks the date from the (fast-forwardable) clock; the app cannot back-date a log.
Also the small read helpers behind the "Engagement" block and the nudge job: last log date and the inactivity streak."""
from datetime import date, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db


class NotLoggedIn(Exception):
    """The student has never logged in to the app, so there is nothing to log yet (API: 403)."""


def today_ist(now: datetime | None = None) -> str:
    return timeutil.ist_date(now or timeutil.now())


def record_study_log(student_id, note: str | None = None) -> dict:
    db = get_db()
    s = db.students.find_one({"_id": student_id}, {"first_app_login_at": 1})
    if s is None:
        raise LookupError(f"Student {student_id} not found")
    if not s.get("first_app_login_at"):
        raise NotLoggedIn("Student has not logged in to the app yet")
    now = timeutil.now()
    day = today_ist(now)
    doc = {"student_id": student_id, "type": "study_log", "date": day, "at": now}
    if note and note.strip():
        doc["note"] = note.strip()[:500]
    try:
        db.engagement_events.insert_one(doc)
    except DuplicateKeyError:
        return {"logged": False, "already_logged": True, "date": day}
    return {"logged": True, "already_logged": False, "date": day}


def last_log_dates(student_ids: list) -> dict:
    """student_id -> newest study-log IST date (YYYY-MM-DD). ONE aggregate for any number of students."""
    out = {}
    if student_ids:
        for r in get_db().engagement_events.aggregate([{"$match": {"student_id": {"$in": student_ids}, "type": "study_log"}},
                                                       {"$group": {"_id": "$student_id", "last": {"$max": "$date"}}}]):
            out[r["_id"]] = r["last"]
    return out


def streak(student: dict, last_log: str | None, today: str) -> tuple[int, str | None]:
    """(missed full days up to and including YESTERDAY, first missed date). Counting starts the day AFTER onboarding finished
    or the day after the last log, whichever is later. (0, None) when there is no streak (e.g. onboarded today)."""
    onboarded = student.get("onboarding_completed_at")
    if not onboarded:
        return 0, None
    base = max(filter(None, [timeutil.ist_date(onboarded) if isinstance(onboarded, datetime) else None, last_log]), default=None)
    if base is None:
        return 0, None
    start = date.fromisoformat(base) + timedelta(days=1)
    end = date.fromisoformat(today) - timedelta(days=1)
    n = (end - start).days + 1
    return (n, start.isoformat()) if n > 0 else (0, None)


def summary(student: dict) -> dict:
    """For the student page: last study log date and the current inactivity streak."""
    last = last_log_dates([student["_id"]]).get(student["_id"])
    today = today_ist()
    n, start = streak(student, last, today)
    return {"last_log": last, "logged_today": last == today, "streak_days": 0 if last == today else n, "streak_start": None if last == today else start,
            "onboarded": bool(student.get("onboarding_completed_at"))}
