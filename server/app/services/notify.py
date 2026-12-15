"""Idempotent notify service with retry + channel fallback.

One notification = ONE outbox row (unique `idempotency_key`) that owns a whole delivery chain:
    channels [ {channel, to}, ... ]  tried in order; every provider attempt is appended to `attempt_log`.
- Calling notify() twice with the same key creates/sends once (row upsert + deduped job).
- Sending runs in a queue job. Transient failure -> up to MAX_TRIES per channel with backoff (job is
  rescheduled via the queue); permanent failure (or retries exhausted) -> next channel; none left -> `failed`.
- Crash safety: the row is marked `sending` BEFORE the provider is called, and the provider logs its
  attempt in a single atomic write. On re-run, `attempt_log` is the truth: if attempt n is already
  logged we apply its outcome and never call the provider again; if it isn't, nothing was sent yet.
- "Needs attention" is derived from the rows themselves (see attention_items), never a separate flag.
"""

from datetime import datetime, timedelta

from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db
from ..workers import queue
from ..workers.registry import register
from . import providers
from .templates import render

MAX_TRIES_PER_CHANNEL = 3
BACKOFF_SECONDS = 30  # 30s after the 1st transient failure, 60s after the 2nd
TERMINAL = ("delivered", "failed")
DEFAULT_CHAINS = {  # fallback order per recipient role (no per-user preferences)
    "parent": ["sms", "whatsapp", "email"],
    "student": ["sms", "whatsapp", "email"],
    "cro": ["sms", "email"],
}
PHONE_CHANNELS = ("sms", "whatsapp")


def _contact(student: dict, role: str) -> tuple[str | None, str | None]:
    if role == "parent":
        return student.get("parent_phone"), student.get("parent_email")
    if role == "student":
        return student.get("student_phone"), student.get("student_email")
    cro = get_db().cros.find_one({"code": student.get("cro_id")}) or {}
    return cro.get("phone"), cro.get("email")


def notify(
    student_id,
    recipient: str,
    kind: str,
    template_key: str,
    idempotency_key: str,
    *,
    channels: list[str] | None = None,
    variables: dict | None = None,
    run_at: datetime | None = None,
    extra: dict | None = None,
) -> dict:
    """Queue a notification (idempotent on idempotency_key). Returns the outbox row."""
    if recipient not in DEFAULT_CHAINS:
        raise ValueError(f"Unknown recipient '{recipient}'")
    chain = DEFAULT_CHAINS[recipient] if channels is None else channels
    if not chain:
        raise ValueError("channels must not be empty")
    for c in chain:
        if c not in providers.PROVIDERS:
            raise providers.UnknownChannel(f"Unknown channel '{c}'. Supported: {', '.join(providers.CHANNELS)}")
    db = get_db()
    student = db.students.find_one({"_id": student_id})
    if student is None:
        raise LookupError(f"Student {student_id} not found")
    phone, email = _contact(student, recipient)
    body = render(template_key, {k: v for k, v in student.items() if isinstance(v, (str, int))} | (variables or {}))
    t = timeutil.now()
    doc = {
        "idempotency_key": idempotency_key,
        "student_id": student_id,
        "recipient_role": recipient,
        "kind": kind,
        "template_key": template_key,
        "body": body,
        "status": "queued",
        "channel_idx": 0,
        "applied_attempt": 0,
        "channels": [{"channel": c, "to": phone if c in PHONE_CHANNELS else email} for c in chain],
        "attempts": 0,
        "attempt_log": [],
        "status_history": [],
        "created_at": t,
    } | (extra or {})  # extra: e.g. {"manual": True, "manual_by": "admin"} for admin resends
    try:
        db.notifications.update_one({"idempotency_key": idempotency_key}, {"$setOnInsert": doc}, upsert=True)
    except DuplicateKeyError:  # concurrent first call won the upsert race
        pass
    queue.enqueue("notify", f"notify:{idempotency_key}", run_at=run_at or t, payload={"idempotency_key": idempotency_key})
    return db.notifications.find_one({"idempotency_key": idempotency_key})


def _tries_in_channel(row: dict, idx: int) -> int:
    return sum(1 for e in row["attempt_log"] if e.get("chain_idx") == idx)


def _apply(row: dict, entry: dict, n: int):
    """Turn attempt n's logged outcome into the next chain state. Returns a datetime if a retry is scheduled.
    The update is guarded by applied_attempt, so applying the same outcome twice is a no-op."""
    notifications = get_db().notifications
    guard = {"_id": row["_id"], "applied_attempt": n - 1}
    idx, now = row["channel_idx"], timeutil.now()
    if entry["status"] == "delivered":
        notifications.update_one(guard, {"$set": {"status": "delivered", "applied_attempt": n, "channel_used": entry["channel"], "delivered_at": entry["at"], "updated_at": now}})
        return None
    if entry["kind"] == "transient" and _tries_in_channel(row, idx) < MAX_TRIES_PER_CHANNEL:
        retry_at = now + timedelta(seconds=BACKOFF_SECONDS * 2 ** (_tries_in_channel(row, idx) - 1))
        notifications.update_one(guard, {"$set": {"status": "retrying", "applied_attempt": n, "next_attempt_at": retry_at, "updated_at": now}})
        return retry_at
    if idx + 1 < len(row["channels"]):  # permanent failure / retries exhausted -> fall back
        notifications.update_one(guard, {"$set": {"status": "queued", "applied_attempt": n, "channel_idx": idx + 1, "updated_at": now}})
    else:
        notifications.update_one(guard, {"$set": {"status": "failed", "applied_attempt": n, "failure_reason": entry["reason"], "updated_at": now}})
    return None


def _attempt(row: dict, n: int) -> dict:
    """Make attempt n unless it is already logged (crash recovery). Returns its log entry."""
    if len(row["attempt_log"]) >= n:
        return row["attempt_log"][n - 1]  # provider already ran for this attempt: never resend
    idx = row["channel_idx"]
    step = row["channels"][idx]
    get_db().notifications.update_one({"_id": row["_id"]}, {"$set": {"status": "sending", "updated_at": timeutil.now()}})
    row = providers.send(
        step["channel"],
        step["to"],
        row["body"],
        template_key=row["template_key"],
        student_id=row["student_id"],
        idempotency_key=row["idempotency_key"],
        record_row_status=False,
        log_extra={"chain_idx": idx},
    )
    return row["attempt_log"][n - 1]


def deliver(idempotency_key: str):
    """Advance the delivery chain as far as possible now; returns a datetime if it must run again later."""
    while True:
        row = get_db().notifications.find_one({"idempotency_key": idempotency_key})
        if row is None or row["status"] in TERMINAL:
            return None
        n = row["applied_attempt"] + 1
        entry = _attempt(row, n)
        row = get_db().notifications.find_one({"_id": row["_id"]})
        again = _apply(row, entry, n)
        if again is not None:
            return again


@register("notify")
def _handler(job: dict):
    return deliver(job["payload"]["idempotency_key"])


# ---- needs-attention, derived from rows (no stored flag that could drift) ----
ATTENTION_QUERY = {"$or": [{"status": "failed"}, {"attempt_log": {"$elemMatch": {"kind": "permanent"}}}]}


def _bad_attempts(r: dict) -> list[dict]:
    """The attempts that make a row a problem: any non-delivered attempt on a failed row, else the permanent ones."""
    return [e for e in r["attempt_log"] if e["status"] != "delivered" and (r["status"] == "failed" or e["kind"] == "permanent")]


def attention_items(student_id=None) -> list[dict]:
    """Rows that failed outright or delivered only after a permanent failure (bad phone/email), plus escalated
    students whose parent is still unresponsive (problem parent_unresponsive). All derived from data.
    A problem DISAPPEARS when it is fixed: a bad attempt to an address is resolved once a LATER attempt to the
    same address for the same student was delivered, or when the student's contact was corrected so the bad address
    is no longer on file (parent/student recipients)."""
    q = dict(ATTENTION_QUERY, **({"student_id": student_id} if student_id else {}))
    rows = list(get_db().notifications.find(q).sort("created_at", 1))
    good: dict = {}
    if rows:
        ids = list({r["student_id"] for r in rows})
        for g in get_db().notifications.find({"student_id": {"$in": ids}, "attempt_log": {"$elemMatch": {"status": "delivered"}}}, {"student_id": 1, "attempt_log": 1}):
            for e in g["attempt_log"]:
                if e["status"] == "delivered":
                    k = (g["student_id"], e["recipient"])
                    good[k] = max(good.get(k, e["at"]), e["at"])
    contacts: dict = {}
    if rows:
        for st in get_db().students.find({"_id": {"$in": ids}}, {"parent_phone": 1, "parent_email": 1, "student_phone": 1}):
            contacts[st["_id"]] = {st.get(f) for f in ("parent_phone", "parent_email", "student_phone")} - {None}
    items = []

    def resolved(r, e) -> bool:
        k = (r["student_id"], e["recipient"])
        if good.get(k) is not None and good[k] > e["at"]:
            return True  # a later delivery to the same address worked
        return r.get("recipient_role") in ("parent", "student") and r["student_id"] in contacts and e["recipient"] not in contacts[r["student_id"]]  # the contact was corrected since

    for r in rows:
        bad = [e for e in _bad_attempts(r) if not resolved(r, e)]
        if r["status"] == "failed":
            tried = [e for e in r["attempt_log"] if e["status"] != "delivered"]
            if tried and not bad:
                continue  # every failed address was later fixed
        elif not bad:
            continue
        items.append(
            {
                "notification_id": r["_id"],
                "student_id": r["student_id"],
                "idempotency_key": r["idempotency_key"],
                "problem": "delivery_failed" if r["status"] == "failed" else "contact_problem",
                "reasons": sorted({e["reason"] for e in bad if e.get("reason")}),
                "status": r["status"],
                "at": r["created_at"],
                "recipients": sorted({e["recipient"] for e in bad if e.get("recipient")}),
                "template_key": r.get("template_key"),
                "recipient_role": r.get("recipient_role"),
            }
        )
    from .escalation import escalation_attention_items  # lazy: escalation imports notify

    return items + escalation_attention_items(student_id)


def student_needs_attention(student_id) -> bool:
    return bool(attention_items(student_id))
