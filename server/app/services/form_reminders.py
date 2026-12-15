"""Form reminders (stage 3): thin wrappers over the shared engine in services/reminders.py (kind "form").
Job `form_reminder:<student_id>:<n>`; scheduled right after the onboarding link goes out (send_onboarding_link)."""

from datetime import datetime

from . import reminders

JOB = reminders.KINDS["form"]["job"]


def schedule_next_form_reminder(student_id, base: datetime | None = None) -> datetime | None:
    """Schedule/re-arm the next form reminder. The resume helper for task 27."""
    return reminders.schedule_next(student_id, "form", base)


def run_form_reminder(student_id, n: int) -> str:
    return reminders.run_reminder(student_id, "form", n)
