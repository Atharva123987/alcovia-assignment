"""Job-type -> handler registry. Handlers are plain sync functions taking the job document and
MUST be safe to re-run (a crash after side effects but before 'done' re-runs the job)."""

from collections.abc import Callable
from datetime import datetime

HANDLERS: dict[str, Callable[[dict], "None | datetime"]] = {}  # may return a datetime to be re-run then


def register(job_type: str):
    def deco(fn: Callable[[dict], None]):
        HANDLERS[job_type] = fn
        return fn

    return deco
