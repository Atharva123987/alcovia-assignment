"""Stage 6 slice: the daily study-log nudge ladder (student -> parent -> CRO). Rule-based, no LLM.

Daily job `study_nudge_daily:<IST date>` runs at `study_nudge_time` (through next_allowed_time, so quiet hours push it to
their end, never skip it). At the END of each run the next occurrence is enqueued (deduped by date) and the app start
bootstraps one if none is pending: restart-safe, no in-memory timers.
For every ONBOARDED, NOT paused student with NO study log on the IST date of the run (the date of the ACTUAL run time, so a job
pushed from 22:00 to 08:00 evaluates the new day):
  1. nudge the student (key study-nudge:<sid>:<date>:student). No student phone -> skip straight to the parent.
  2. `study_parent_delay_hours` later the same day job `study_nudge_parent:<sid>:<date>` re-checks the log (logged/paused -> sends
     nothing) and nudges the parent (study-nudge:<sid>:<date>:parent). It also goes through quiet hours; if that pushes it past
     midnight it is stale and skipped (the next daily run covers the new day).
  3. after `study_cro_after_days` consecutive missed days (up to yesterday, counted from the day after onboarding/last log) ONE CRO
     escalation per streak: key study-escalation:<sid>:<first missed date>. A log ends the streak; a new streak can escalate again.
`inactivity_days`: nudges start once the consecutive missed days INCLUDING today reach it (default 1 = from the first missed day).
Students are processed in `BATCH` pages (by _id) with ONE aggregate per page; every message has an idempotency key, so a re-run
(crash, double run) sends nothing twice. Next steps (not built): class / mentor session tracking as more engagement event types."""
import logging
from datetime import date, datetime, timedelta

from ..core import timeutil
from ..db import get_db
from ..workers import queue
from ..workers.registry import register
from . import engagement, stage as stage_svc
from .notify import notify
from .quiet_hours import next_allowed_time
from .settings import get_settings

log = logging.getLogger("study_nudge")
DAILY_JOB, PARENT_JOB = "study_nudge_daily", "study_nudge_parent"
BATCH = 100
PROJECTION = {"parent_name": 1, "parent_phone": 1, "parent_email": 1, "student_name": 1, "student_phone": 1, "cro_id": 1, "onboarding_completed_at": 1,
              "paused": 1, "created_at": 1, "link_sent_at": 1, "form_completed_at": 1, "app_link_sent_at": 1, "first_app_login_at": 1}


def _hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def next_occurrence(after: datetime, cfg: dict | None = None) -> tuple[str, datetime]:
    """(IST date, run_at) of the first study_nudge_time strictly after `after`; run_at is pushed out of quiet hours."""
    cfg = cfg or get_settings()
    h, m = _hhmm(cfg["study_nudge_time"])
    d = timeutil.to_ist(after).date()
    for _ in range(3):
        at = timeutil.from_ist(d.year, d.month, d.day, h, m)
        if at > after:
            return d.isoformat(), next_allowed_time(at, cfg)
        d += timedelta(days=1)
    raise RuntimeError("unreachable")


def schedule_next_daily(after: datetime | None = None) -> bool:
    day, run_at = next_occurrence(after or timeutil.now())
    return queue.enqueue(DAILY_JOB, f"{DAILY_JOB}:{day}", run_at=run_at, payload={"date": day})


def ensure_daily_job() -> bool:
    """App-start bootstrap: make sure exactly one upcoming daily job exists. Idempotent (also across restarts)."""
    db = get_db()
    if db.jobs.count_documents({"type": DAILY_JOB, "status": {"$in": ["pending", "running"]}}, limit=1):
        return False
    day, run_at = next_occurrence(timeutil.now())
    if queue.enqueue(DAILY_JOB, f"{DAILY_JOB}:{day}", run_at=run_at, payload={"date": day}):
        return True
    # that date's job exists but is finished/failed (chain broke): re-arm it rather than leave no daily job
    return db.jobs.update_one({"dedupe_key": f"{DAILY_JOB}:{day}", "status": {"$in": ["done", "failed"]}},
                              {"$set": {"status": "pending", "run_at": run_at, "attempts": 0}, "$unset": {"last_error": ""}}).modified_count == 1


def _ctx(student: dict, **extra) -> dict:
    info = stage_svc.get_stage(student)
    return {"stage": info.stage, **extra}


def _parent_nudge(student: dict, today: str, missed: int, reason: str | None = None):
    sid = student["_id"]
    if not (student.get("parent_phone") or student.get("parent_email")):
        return None
    channels = ["sms", "whatsapp"] if student.get("parent_phone") else ["email"]
    return notify(sid, "parent", "study_nudge_parent", "nudge_parent", f"study-nudge:{sid}:{today}:parent", channels=channels,
                  variables={"missed_days": missed}, extra={"reason": reason} if reason else None)


def _process(student: dict, last: str | None, today: str, now: datetime, cfg: dict, counts: dict) -> None:
    if last == today:
        counts["logged"] += 1
        return
    sid = student["_id"]
    missed, start = engagement.streak(student, last, today)
    if missed + 1 < cfg["inactivity_days"]:
        counts["below_threshold"] += 1
        return
    if student.get("student_phone"):
        notify(sid, "student", "study_nudge_student", "nudge_student", f"study-nudge:{sid}:{today}:student", channels=["sms", "whatsapp"], variables={"missed_days": missed + 1})
        queue.enqueue(PARENT_JOB, f"{PARENT_JOB}:{sid}:{today}", run_at=next_allowed_time(now + timedelta(hours=cfg["study_parent_delay_hours"]), cfg),
                      payload={"student_id": str(sid), "date": today})
        counts["student_nudged"] += 1
    else:                                                       # nobody to nudge directly: go straight to the parent
        if _parent_nudge(student, today, missed + 1, reason="student_no_phone") is not None:
            counts["parent_nudged"] += 1
    if missed >= cfg["study_cro_after_days"]:
        notify(sid, "cro", "study_escalation", "study_escalation_cro", f"study-escalation:{sid}:{start}",
               variables=_ctx(student, last_log=last or "never", days_inactive=missed, streak_start=start))
        counts["escalated"] += 1


def run_daily(now: datetime | None = None) -> dict:
    """One daily check over all onboarded, un-paused students, in pages of BATCH. Safe to run any number of times."""
    now = now or timeutil.now()
    today, cfg, db = engagement.today_ist(now), get_settings(), get_db()
    counts = {"checked": 0, "logged": 0, "below_threshold": 0, "student_nudged": 0, "parent_nudged": 0, "escalated": 0}
    after = None
    while True:
        q = {"onboarding_completed_at": {"$type": "date"}, "paused": {"$ne": True}} | ({"_id": {"$gt": after}} if after else {})
        page = list(db.students.find(q, PROJECTION).sort("_id", 1).limit(BATCH))
        if not page:
            break
        last = engagement.last_log_dates([s["_id"] for s in page])
        for s in page:
            counts["checked"] += 1
            try:
                _process(s, last.get(s["_id"]), today, now, cfg, counts)
            except Exception:                                   # one bad student must not stop the rest; the job then retries (keys make it safe)
                log.exception("study nudge failed for %s", s["_id"])
                counts["failed"] = counts.get("failed", 0) + 1
        after = page[-1]["_id"]
    return counts


def run_parent_followup(student_id, day: str, now: datetime | None = None) -> str:
    now = now or timeutil.now()
    s = get_db().students.find_one({"_id": student_id}, PROJECTION)
    if s is None or not s.get("onboarding_completed_at"):
        return "ignored"
    if s.get("paused"):
        return "paused"
    if engagement.today_ist(now) != day:
        return "stale"                                          # pushed past midnight by quiet hours: the next daily run owns the new day
    last = engagement.last_log_dates([student_id]).get(student_id)
    if last == day:
        return "logged"
    missed, _ = engagement.streak(s, last, day)
    _parent_nudge(s, day, missed + 1)
    return "sent"


@register(DAILY_JOB)
def _daily(job: dict):
    run = run_daily()
    schedule_next_daily()                                       # even if some students failed: tomorrow's job must exist
    if run.get("failed"):
        raise RuntimeError(f"study nudge failed for {run['failed']} student(s); will retry")


@register(PARENT_JOB)
def _followup(job: dict):
    from bson import ObjectId
    run_parent_followup(ObjectId(job["payload"]["student_id"]), job["payload"]["date"])
