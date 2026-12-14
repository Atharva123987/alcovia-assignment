"""Idempotent student enrollment: ONE function for every trigger source (payment webhook, admin trial).

Design (no multi-document transaction; every step is idempotent and re-run on every call, so a retry
of the same event_key REPAIRS a half-finished enrollment):
  1. insert `trigger_events` {event_key UNIQUE, student_id pre-generated}   <- the idempotency gate
  2. assign a CRO once (round-robin), stored on the event so retries reuse the same CRO
  3. upsert the student by that pre-generated _id ($setOnInsert)
  4. enqueue `send_onboarding_link` deduped by student id
Whoever loses the race at step 1 (or calls again later) just re-runs 2-4, which are no-ops when done.
"""
import re
from dataclasses import dataclass

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db
from ..workers import queue

SOURCES = ("razorpay", "trial")
LINK_JOB = "send_onboarding_link"


class EnrollmentError(ValueError):
    """Bad enrollment input (reported clearly to the caller)."""


@dataclass
class EnrollResult:
    student: dict
    created: bool  # True only for the call that inserted the trigger event


def _clean(v) -> str:
    return (v or "").strip() if isinstance(v, str) or v is None else str(v).strip()


def _validate(source: str, event_key: str, parent: dict, student: dict) -> tuple[dict, dict]:
    if source not in SOURCES:
        raise EnrollmentError(f"Unknown source '{source}'. Supported: {', '.join(SOURCES)}")
    if not _clean(event_key):
        raise EnrollmentError("event_key is required")
    p = {"name": _clean(parent.get("name")), "phone": _clean(parent.get("phone")), "email": _clean(parent.get("email")).lower()}
    s = {"name": _clean(student.get("name")), "phone": _clean(student.get("phone"))}
    if not p["phone"] and not p["email"]:
        raise EnrollmentError("Parent phone or email is required (both are missing)")
    if not s["name"]:
        raise EnrollmentError("Student name is required")
    return p, s


def _assign_cro() -> str:
    """Round-robin over CROs sorted by code, using an atomic counter."""
    db = get_db()
    cros = sorted(c["code"] for c in db.cros.find({}, {"code": 1}))
    if not cros:
        raise EnrollmentError("No CROs configured; cannot assign one")
    n = db.settings.find_one_and_update({"_id": "counters"}, {"$inc": {"cro_rr": 1}}, upsert=True, return_document=True)["cro_rr"]
    return cros[(n - 1) % len(cros)]


def _create_student(event: dict, parent: dict, student: dict) -> None:
    doc = {"event_key": event["event_key"], "source": event["source"], "student_name": student["name"],
           "student_phone": student["phone"] or None, "parent_name": parent["name"], "parent_phone": parent["phone"] or None,
           "parent_email": parent["email"] or None, "cro_id": event["cro_id"], "created_at": event["created_at"]}
    try:
        get_db().students.update_one({"_id": event["student_id"]}, {"$setOnInsert": doc}, upsert=True)
    except DuplicateKeyError:  # a concurrent caller created it first: fine
        pass


def _enqueue_link_job(student_id: ObjectId) -> None:
    queue.enqueue(LINK_JOB, f"{LINK_JOB}:{student_id}", payload={"student_id": str(student_id)})


def enroll_student(source: str, event_key: str, parent: dict, student: dict) -> EnrollResult:
    """parent={name, phone, email}, student={name, phone}. Safe to call any number of times per event_key."""
    p, s = _validate(source, event_key, parent, student)
    db = get_db()
    event_key = _clean(event_key)
    created = False
    try:  # step 1: the idempotency gate
        db.trigger_events.insert_one({"event_key": event_key, "source": source, "student_id": ObjectId(), "cro_id": None,
                                      "created_at": timeutil.now(), "payload": {"parent": p, "student": s}})
        created = True
    except DuplicateKeyError:
        pass
    event = db.trigger_events.find_one({"event_key": event_key})
    if event["cro_id"] is None:  # step 2 (first call, or repair after a crash); the guarded set picks one winner
        db.trigger_events.update_one({"_id": event["_id"], "cro_id": None}, {"$set": {"cro_id": _assign_cro()}})
        event = db.trigger_events.find_one({"_id": event["_id"]})
    stored = event["payload"]  # always build from what the FIRST call recorded, never from a later differing call
    _create_student(event, stored["parent"], stored["student"])      # step 3
    _enqueue_link_job(event["student_id"])                            # step 4
    return EnrollResult(db.students.find_one({"_id": event["student_id"]}), created)
