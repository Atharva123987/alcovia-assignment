"""Admin-configurable settings (doc `settings/_id:"config"`). Read from the DB on EVERY call: no cache, so an
edit is visible to the next reader (worker, API) immediately and across restarts/processes.

Changing a setting affects only things scheduled AFTER the change; jobs already queued keep their run_at.
`clock_offset_ms` lives in the same doc but is owned by the clock endpoints and is not editable here."""
import math
import re


DEFAULTS = {
    "reminder_interval_hours": 4,    # gap between reminders (hours)
    "max_reminders": 6,              # reminders sent, then ONE CRO escalation (single source of truth)
    "quiet_start": "20:00",          # IST; no reminders from here ...
    "quiet_end": "08:00",            # ... until here (a due reminder is pushed to quiet_end, never skipped)
    "link_ttl_hours": 72,            # onboarding link lifetime
    "inactivity_days": 1,            # consecutive days without a study log (counting today) before nudges start; 1 = nudge from the first missed day
    "study_nudge_time": "18:00",     # IST time of the daily study-log check (goes through quiet hours)
    "study_parent_delay_hours": 1,   # student not logged this long after the student nudge -> nudge the parent (same day)
    "study_cro_after_days": 3,       # consecutive missed days (up to yesterday) before the ONE CRO escalation per streak
    "stuck_threshold_hours": 24,     # a student sitting in one stage longer than this is "stuck"
    "apk_url": "https://alcovia.example/app.apk",
}
HOURLY = {"reminder_interval_hours": (168, "reminder_interval_hours"), "link_ttl_hours": (720, "link_ttl_hours"),
          "stuck_threshold_hours": (720, "stuck_threshold_hours"), "study_parent_delay_hours": (24, "study_parent_delay_hours")}  # key -> (max, name); all must be > 0
INTS = {"max_reminders": (1, 20), "inactivity_days": (1, 365), "study_cro_after_days": (1, 365)}
TIMES = ("quiet_start", "quiet_end", "study_nudge_time")
OBSOLETE = {"escalation_after": "the CRO escalation happens after max_reminders reminders, so set max_reminders",
            "quiet_start_hour": "use quiet_start (HH:MM)", "quiet_end_hour": "use quiet_end (HH:MM)"}  # stripped from stored docs at startup
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class SettingsError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check(key, v) -> str | None:
    """Return a problem message, or None if v is fine for key."""
    if key in HOURLY:
        hi = HOURLY[key][0]
        if not _is_number(v):
            return f"{key} must be a number"
        return None if 0 < v <= hi else f"{key} must be > 0 and <= {hi}"
    if key in INTS:
        lo, hi = INTS[key]
        if not isinstance(v, int) or isinstance(v, bool):
            return f"{key} must be a whole number"
        return None if lo <= v <= hi else f"{key} must be between {lo} and {hi}"
    if key in TIMES:
        return None if isinstance(v, str) and _HHMM.match(v) else f"{key} must be HH:MM (24h, e.g. 08:00)"
    if key == "apk_url":
        return None if isinstance(v, str) and re.match(r"^https?://\S+$", v) and len(v) <= 500 else "apk_url must be an http(s) URL"
    if key in OBSOLETE:
        return f"'{key}' no longer exists: {OBSOLETE[key]}"
    return f"unknown setting '{key}'"


def _db():
    from ..db import get_db  # lazy: db.seed imports this module
    return get_db()


def get_settings() -> dict:
    """All editable settings, typed, from the DB; a missing or corrupt stored value falls back to its default."""
    doc = _db().settings.find_one({"_id": "config"}) or {}
    return {k: (doc[k] if k in doc and _check(k, doc[k]) is None else d) for k, d in DEFAULTS.items()}


def update_settings(partial: dict) -> dict:
    """Validate the WHOLE partial against the resulting settings, then write it in one $set (all or nothing)."""
    if not isinstance(partial, dict) or not partial:
        raise SettingsError(["send at least one setting to change"])
    problems = []
    for k, v in partial.items():
        if k == "clock_offset_ms":
            problems.append("clock_offset_ms is not editable here (use /admin/clock)")
        elif (p := _check(k, v)) is not None:
            problems.append(p)
    if problems:
        raise SettingsError(problems)
    merged = get_settings() | partial
    if merged["quiet_start"] == merged["quiet_end"]:
        problems.append("quiet_start and quiet_end must differ")
    if problems:
        raise SettingsError(problems)
    _db().settings.update_one({"_id": "config"}, {"$set": partial}, upsert=True)
    return get_settings()
