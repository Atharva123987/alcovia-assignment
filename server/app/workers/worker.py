"""Worker: `tick()` does one unit of work (easy to call from tests); `run_forever()` loops it.
The loop holds no state: stopping/killing it loses nothing because the DB is the queue."""

import asyncio
import logging
import os
import traceback
from datetime import datetime

from ..core.config import worker_interval_seconds
from . import queue
from .registry import HANDLERS

log = logging.getLogger("worker")
MAX_JOBS_PER_TICK = 50
WORKER_ID = f"worker-{os.getpid()}"


def tick(worker_id: str = WORKER_ID, max_jobs: int = MAX_JOBS_PER_TICK) -> int:
    """Recover expired leases, then run every currently-due job. Returns number of jobs run."""
    queue.recover_expired_leases()
    ran = 0
    while ran < max_jobs and (job := queue.claim_one(worker_id)):
        ran += 1
        try:
            handler = HANDLERS.get(job["type"])
            if handler is None:
                raise LookupError(f"no handler registered for job type '{job['type']}'")
            again = handler(job)
            if isinstance(again, datetime):  # handler wants another go later (e.g. retry backoff)
                queue.reschedule(job, again)
            else:
                queue.mark_done(job)
        except Exception as e:  # handler failures are recorded, never swallowed silently
            status = queue.mark_error(job, f"{type(e).__name__}: {e}")
            log.warning("job %s (%s) attempt %s -> %s: %s", job["dedupe_key"], job["type"], job["attempts"], status, e)
            if status == "failed":
                log.error("job %s failed permanently\n%s", job["dedupe_key"], traceback.format_exc())
    return ran


async def run_forever(interval: float | None = None) -> None:
    interval = worker_interval_seconds() if interval is None else interval
    while True:
        try:
            await asyncio.to_thread(tick)
        except Exception:  # e.g. Mongo blip: log and keep looping
            log.exception("worker tick failed")
        await asyncio.sleep(interval)
