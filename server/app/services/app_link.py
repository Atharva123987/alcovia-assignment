"""Job `send_app_link` (queued by the parent form submit): send the APK link right away.

Messages, each with its own idempotency key so a re-run never resends:
    app-link:<sid>:parent   parent: SMS then WhatsApp (email only if the parent gave no phone)
    app-link:<sid>:student  student's mobile, ONLY if a student number was given
    app-link:<sid>:cro      "form completed, app link sent"
Each is queued independently; if queueing one raises, the others are still queued and the job then raises so the
queue retries (the keys make that safe). `app_link_sent_at` is the fact task 19 derives "awaiting app install" from
and the schedule base for the install reminders (task 18, scheduled at the end of this handler); it is set once, after all messages are queued.
No quiet-hours delay (the parent has just submitted the form) and no pause check, same as task 10."""
from bson import ObjectId

from ..core import timeutil
from ..db import get_db
from ..workers.registry import register
from .notify import notify
from .onboarding_form import APP_LINK_JOB
from .settings import get_settings


def send_app_link(student_id) -> None:
    db = get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    variables = {"apk_url": get_settings()["apk_url"]}
    parent_channels = ["sms", "whatsapp"] if student.get("parent_phone") else ["email"]
    msgs = [("parent", "app_link_parent", "apk_parent", f"app-link:{student_id}:parent", parent_channels)]
    if student.get("student_phone"):                      # no student number: no student message, not an error
        msgs.append(("student", "app_link_student", "apk_student", f"app-link:{student_id}:student", ["sms", "whatsapp"]))
    msgs.append(("cro", "app_link_cro", "link_form_done_cro", f"app-link:{student_id}:cro", None))
    errors = []
    for recipient, kind, template, key, channels in msgs:
        try:
            notify(student_id, recipient, kind, template, key, channels=channels, variables=variables)
        except Exception as e:                            # one recipient failing to queue must not block the others
            errors.append(e)
    if errors:
        raise errors[0]
    db.students.update_one({"_id": student_id, "app_link_sent_at": {"$exists": False}}, {"$set": {"app_link_sent_at": timeutil.now()}})
    after = db.students.find_one({"_id": student_id})
    if not after.get("install_reminders_sent"):    # first install reminder: app_link_sent_at + interval (deduped, so re-runs are safe)
        from .install_reminders import schedule_next_install_reminder
        schedule_next_install_reminder(student_id, base=after["app_link_sent_at"])


@register(APP_LINK_JOB)
def _handler(job: dict):
    send_app_link(ObjectId(job["payload"]["student_id"]))
