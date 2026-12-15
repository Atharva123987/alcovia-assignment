"""Mock channel providers (sms, whatsapp, email) + the outbox.

`send()` is the provider interface. Every call upserts ONE row in `notifications` (the outbox) keyed by
`idempotency_key` and counts attempts on it. The providers are deliberately dumb: no dedupe, retry or
channel fallback here (that is the notify service, task 05). Nothing leaves the process.

Magic values (so failures are demonstrable):
  phone ending 0000 ........ permanent failure: invalid number
  phone ending 9999 ........ transient failure on the FIRST attempt, succeeds afterwards
  email @bounce.test ....... bounced (permanent)
Statuses: sent -> delivered (mock delivery receipt) | failed | bounced.
"""

import re
import uuid
from dataclasses import dataclass

from ..core import timeutil
from ..db import get_db

CHANNELS = ("sms", "whatsapp", "email")


class UnknownChannel(ValueError):
    pass


@dataclass
class Outcome:
    ok: bool
    kind: str | None = None  # "permanent" | "transient" when not ok
    reason: str | None = None
    status: str = "failed"  # status to record when not ok ("failed" | "bounced")


class PhoneProvider:
    """sms / whatsapp: identical mock behaviour."""

    def deliver(self, to: str, attempt: int) -> Outcome:
        digits = re.sub(r"\D", "", to)
        if not 10 <= len(digits) <= 15 or digits.endswith("0000"):
            return Outcome(False, "permanent", "invalid_number")
        if digits.endswith("9999") and attempt == 1:
            return Outcome(False, "transient", "temporary_gateway_error")
        return Outcome(True)


class EmailProvider:
    def deliver(self, to: str, attempt: int) -> Outcome:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
            return Outcome(False, "permanent", "invalid_email", "bounced")
        if to.lower().endswith("@bounce.test"):
            return Outcome(False, "permanent", "email_bounced", "bounced")
        return Outcome(True)


PROVIDERS = {"sms": PhoneProvider(), "whatsapp": PhoneProvider(), "email": EmailProvider()}


def send(channel: str, to: str | None, body: str, *, template_key: str, student_id=None, idempotency_key: str | None = None, record_row_status: bool = True, log_extra: dict | None = None) -> dict:
    """Send via a mock provider and record the result in the outbox. Returns the outbox row.

    Every call appends ONE entry to the row's `attempt_log` in a single atomic write (so an attempt is
    either fully recorded or not at all). With record_row_status=False the caller (notify service) owns
    the row-level `status`; the provider only logs the attempt.

    Unknown channel -> UnknownChannel (a programming error; nothing recorded).
    Missing recipient -> recorded as a failed attempt (never silently skipped).
    """
    provider = PROVIDERS.get(channel)
    if provider is None:
        raise UnknownChannel(f"Unknown channel '{channel}'. Supported: {', '.join(CHANNELS)}")
    notifications = get_db().notifications
    t = timeutil.now()
    row = notifications.find_one_and_update(
        {"idempotency_key": idempotency_key or f"adhoc:{uuid.uuid4().hex}"},
        {
            "$setOnInsert": {
                "student_id": student_id,
                "channel": channel,
                "recipient": to or "",
                "template_key": template_key,
                "body": body,
                "created_at": t,
                "status_history": [],
                "attempts": 0,
                "attempt_log": [],
            }
        },
        upsert=True,
        return_document=True,
    )
    attempt = row["attempts"] + 1
    in_channel = 1 + sum(1 for e in row.get("attempt_log", []) if e["channel"] == channel)  # per-channel attempt no.

    recipient = (to or "").strip()
    outcome = Outcome(False, "permanent", "missing_recipient") if not recipient else provider.deliver(recipient, in_channel)
    t1 = timeutil.now()
    status = "delivered" if outcome.ok else outcome.status
    entry = {
        "attempt": attempt,
        "channel": channel,
        "attempt_in_channel": in_channel,
        "recipient": recipient,
        "status": status,
        "kind": outcome.kind,
        "reason": outcome.reason,
        "at": t1,
        **(log_extra or {}),
    }
    update = {"$inc": {"attempts": 1}, "$push": {"attempt_log": entry}, "$set": {"updated_at": t1}}
    if record_row_status:
        steps = [{"status": "sent", "at": t1}, {"status": "delivered", "at": timeutil.now()}] if outcome.ok else [{"status": status, "at": t1, "reason": outcome.reason}]
        update["$push"]["status_history"] = {"$each": steps}
        update["$set"].update({"status": status, "failure_kind": outcome.kind, "failure_reason": outcome.reason})
        if outcome.ok:
            update["$set"].update({"sent_at": t1, "delivered_at": steps[-1]["at"]})
    return notifications.find_one_and_update({"_id": row["_id"]}, update, return_document=True)
