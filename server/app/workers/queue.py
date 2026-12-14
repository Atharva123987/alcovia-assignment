"""DB-backed job queue (collection `jobs`). All state lives in MongoDB; nothing is held in memory.

status: pending -> running -> done | failed   (failed = out of retries; stays visible)
- dedupe_key is unique: enqueueing the same key twice is a no-op.
- claim is one atomic find_one_and_update, so two workers can never take the same job.
- run_at is compared against the (fast-forwardable) clock now(); leases use real time.
"""
import uuid
from datetime import datetime, timedelta

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from ..core import timeutil
from ..db import get_db

LEASE_SECONDS = 60
DEFAULT_MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 30
BACKOFF_CAP_SECONDS = 3600


def enqueue(job_type: str, dedupe_key: str, run_at: datetime | None = None, payload: dict | None = None,
            max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> bool:
    """Create a job unless one with this dedupe_key exists. Returns True if newly created."""
    doc = {
        "type": job_type, "payload": payload or {}, "run_at": run_at or timeutil.now(), "status": "pending",
        "attempts": 0, "max_attempts": max_attempts, "created_at": timeutil.now(),
    }
    try:
        res = get_db().jobs.update_one({"dedupe_key": dedupe_key}, {"$setOnInsert": doc}, upsert=True)
    except DuplicateKeyError:  # lost an upsert race: the other writer created it
        return False
    return res.upserted_id is not None


def recover_expired_leases() -> int:
    """Jobs 'running' whose lease expired (worker crashed/killed) go back to pending."""
    res = get_db().jobs.update_many(
        {"status": "running", "lease_until": {"$lt": timeutil.real_now()}},
        {"$set": {"status": "pending"}, "$unset": {"lease_until": "", "lease_token": "", "worker_id": ""}},
    )
    return res.modified_count


def claim_one(worker_id: str, lease_seconds: int = LEASE_SECONDS) -> dict | None:
    return get_db().jobs.find_one_and_update(
        {"status": "pending", "run_at": {"$lte": timeutil.now()}},
        {"$set": {"status": "running", "worker_id": worker_id, "lease_token": uuid.uuid4().hex,
                  "lease_until": timeutil.real_now() + timedelta(seconds=lease_seconds)},
         "$inc": {"attempts": 1}},
        sort=[("run_at", ASCENDING)], return_document=ReturnDocument.AFTER,
    )


def mark_done(job: dict) -> None:
    # guarded by lease_token: a worker whose lease was taken over can't overwrite the new owner's result
    get_db().jobs.update_one(
        {"_id": job["_id"], "lease_token": job["lease_token"]},
        {"$set": {"status": "done", "finished_at": timeutil.now(), "last_error": None},
         "$unset": {"lease_until": "", "lease_token": ""}})


def backoff_seconds(attempts: int) -> int:
    return min(BACKOFF_BASE_SECONDS * 2 ** (attempts - 1), BACKOFF_CAP_SECONDS)


def mark_error(job: dict, error: str) -> str:
    """Retry with exponential backoff, or mark failed once attempts are exhausted. Returns new status."""
    exhausted = job["attempts"] >= job["max_attempts"]
    update = {"status": "failed" if exhausted else "pending", "last_error": error[:500]}
    if exhausted:
        update["finished_at"] = timeutil.now()
    else:
        update["run_at"] = timeutil.now() + timedelta(seconds=backoff_seconds(job["attempts"]))
    get_db().jobs.update_one(
        {"_id": job["_id"], "lease_token": job["lease_token"]},
        {"$set": update, "$unset": {"lease_until": "", "lease_token": ""}})
    return update["status"]


def reschedule(job: dict, run_at: datetime) -> None:
    """Handler asked to run again later (not a failure): back to pending, attempts reset."""
    get_db().jobs.update_one(
        {"_id": job["_id"], "lease_token": job["lease_token"]},
        {"$set": {"status": "pending", "run_at": run_at, "attempts": 0},
         "$unset": {"lease_until": "", "lease_token": ""}})
