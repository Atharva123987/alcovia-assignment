"""Job `send_onboarding_link`: send the parent their onboarding link and tell the CRO.

Three notifications, each with its own idempotency key (so each is created/sent at most once):
    onboard-link:<sid>:parent:phone   parent, SMS then WhatsApp (only if the parent has a phone)
    onboard-link:<sid>:parent:email   parent, email only        (only if the parent has an email)
    onboard-link:<sid>:cro            assigned CRO, default CRO chain (no link in it)

Re-run safety. issue_link() invalidates older links and the raw token is never stored, so a re-run must not
issue a second link once one has been sent. The outbox rows already hold the rendered message, so on a re-run
we read the URL back out of an existing parent row and reuse it. Crash windows:
  - before any parent row exists: the issued link was never sent, so issuing a fresh one is harmless;
  - after the first parent row exists: the URL is recovered from it, no new link is issued.
The parent and CRO messages are independent: one failing to be queued never stops the others.
No quiet-hours delay: this first message goes out immediately.
"""
import re

from ..core import timeutil
from ..db import get_db
from ..workers.registry import register
from .enrollment import LINK_JOB
from .links import issue_link, ttl_hours
from .notify import notify

URL_IN_BODY = re.compile(r"https?://\S+?/onboard/[A-Za-z0-9_-]{16,128}")


def latest_sent_url(student_id) -> str | None:
    """The newest link URL we already sent this student's parent (first message or any reminder), read back from
    the outbox. Never issues a token: issue_link would invalidate the link the parent already holds."""
    rows = get_db().notifications.find({"idempotency_key": {"$regex": f"^(onboard-link|form-reminder):{student_id}:.*parent:"}}).sort([("created_at", -1), ("_id", -1)])
    for r in rows:
        m = URL_IN_BODY.search(r["body"])
        if m:
            return m.group(0)
    return None


def send_onboarding_link(student_id) -> None:
    db = get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    errors = []

    def attempt(fn):  # one message failing to queue must not block the others
        try:
            fn()
        except Exception as e:
            errors.append(e)

    parent_msgs = []  # (key, channels)
    if student.get("parent_phone"):
        parent_msgs.append((f"onboard-link:{student_id}:parent:phone", ["sms", "whatsapp"]))
    if student.get("parent_email"):
        parent_msgs.append((f"onboard-link:{student_id}:parent:email", ["email"]))
    if parent_msgs:
        url = latest_sent_url(student_id) or issue_link(student_id).url
        variables = {"link": url, "ttl_hours": ttl_hours()}
        for key, channels in parent_msgs:
            attempt(lambda key=key, channels=channels: notify(student_id, "parent", "onboarding_link", "link", key,
                                                               channels=channels, variables=variables))
    attempt(lambda: notify(student_id, "cro", "cro_new_student", "link_cro", f"onboard-link:{student_id}:cro"))
    if errors:
        raise errors[0]
    # Marked once the messages are queued (delivery results live on the outbox rows, not here).
    db.students.update_one({"_id": student_id, "link_sent_at": {"$exists": False}}, {"$set": {"link_sent_at": timeutil.now()}})
    after = db.students.find_one({"_id": student_id})
    if not after.get("form_reminders_sent"):       # first reminder: link_sent_at + interval (deduped, so re-runs are safe)
        from .form_reminders import schedule_next_form_reminder
        schedule_next_form_reminder(student_id, base=after["link_sent_at"])


@register(LINK_JOB)
def _handler(job: dict):
    from bson import ObjectId
    send_onboarding_link(ObjectId(job["payload"]["student_id"]))
