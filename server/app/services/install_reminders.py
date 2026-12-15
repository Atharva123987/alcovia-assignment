"""Install reminders (stage 4): thin wrappers over the shared engine in services/reminders.py (kind "install").
Job `install_reminder:<student_id>:<n>`; scheduled right after the APK link goes out (send_app_link, which sets
app_link_sent_at) and stopped by the first authenticated app login (`first_app_login_at`)."""

from datetime import datetime

from . import reminders

JOB = reminders.KINDS["install"]["job"]


def schedule_next_install_reminder(student_id, base: datetime | None = None) -> datetime | None:
    """Schedule/re-arm the next install reminder. The resume helper for task 27."""
    return reminders.schedule_next(student_id, "install", base)


def run_install_reminder(student_id, n: int) -> str:
    return reminders.run_reminder(student_id, "install", n)
