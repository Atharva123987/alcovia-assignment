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
    kind: str | None = None    # "permanent" | "transient" when not ok
    reason: str | None = None
    status: str = "failed"     # status to record when not ok ("failed" | "bounced")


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


def send(channel: str, to: str | None, body: str, *, template_key: str, student_id=None,
         idempotency_key: str | None = None) -> dict:
    """Send via a mock provider and record the result in the outbox. Returns the outbox row.

    Unknown channel -> UnknownChannel (a programming error; nothing recorded).
    Missing recipient -> recorded as a failed row (never silently skipped).
    """
    provider = PROVIDERS.get(channel)
    if provider is None:
        raise UnknownChannel(f"Unknown channel '{channel}'. Supported: {', '.join(CHANNELS)}")
    notifications = get_db().notifications
    t = timeutil.now()
    row = notifications.find_one_and_update(
        {"idempotency_key": idempotency_key or f"adhoc:{uuid.uuid4().hex}"},
        {"$setOnInsert": {"student_id": student_id, "channel": channel, "recipient": to or "", "template_key": template_key,
                          "body": body, "created_at": t, "status_history": []},
         "$inc": {"attempts": 1}, "$set": {"updated_at": t}},
        upsert=True, return_document=True)
    key, attempt = {"_id": row["_id"]}, row["attempts"]

    recipient = (to or "").strip()
    outcome = Outcome(False, "permanent", "missing_recipient") if not recipient else provider.deliver(recipient, attempt)
    if not outcome.ok:
        t = timeutil.now()
        notifications.update_one(key, {"$set": {"status": outcome.status, "failure_kind": outcome.kind,
                                                "failure_reason": outcome.reason, "updated_at": t},
                                       "$push": {"status_history": {"status": outcome.status, "at": t, "reason": outcome.reason}}})
    else:
        sent_at = timeutil.now()
        notifications.update_one(key, {"$set": {"status": "sent", "sent_at": sent_at, "failure_kind": None, "failure_reason": None, "updated_at": sent_at},
                                       "$push": {"status_history": {"status": "sent", "at": sent_at}}})
        _mock_delivery_receipt(key)
    return notifications.find_one(key)


def _mock_delivery_receipt(key: dict) -> None:
    """Stand-in for the provider's delivery webhook: sent -> delivered."""
    t = timeutil.now()
    get_db().notifications.update_one(key, {"$set": {"status": "delivered", "delivered_at": t, "updated_at": t},
                                            "$push": {"status_history": {"status": "delivered", "at": t}}})
