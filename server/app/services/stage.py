"""Pipeline stage, DERIVED from facts on the student doc. It is never stored (there is no `stage` field anywhere).

    Triggered                 the student doc exists            since students.created_at
    Link sent                 link_sent_at                      (stage 2: onboarding link out)
    Form completed            form_completed_at
    App link sent             app_link_sent_at                  (awaiting install)
    Installed and logged in   first_app_login_at
    Onboarded                 onboarding_completed_at

Rule for out-of-order data: the stage is the FURTHEST stage whose fact is set (max over facts) and `stage_since` is
that fact's timestamp. Earlier facts that are missing are listed in `inconsistent` (e.g. a first login before the
form was recorded) so an admin can see the anomaly; nothing crashes. A fact counts only if it is a datetime.
`paused` is shown alongside the stage, never instead of it. Pure functions: no DB access, so unit-testable."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

from ..core import timeutil

STAGES = [  # (name, the student field holding the fact)
    ("Triggered", "created_at"),
    ("Link sent", "link_sent_at"),
    ("Form completed", "form_completed_at"),
    ("App link sent", "app_link_sent_at"),
    ("Installed and logged in", "first_app_login_at"),
    ("Onboarded", "onboarding_completed_at"),
]
FACT_FIELDS = [f for _, f in STAGES] + ["paused"]
PROJECTION = {f: 1 for f in FACT_FIELDS} | {"student_name": 1, "parent_name": 1}   # load only what the stage needs


def _aware(v) -> datetime | None:
    """Mongo returns naive UTC datetimes unless the client is tz-aware: accept both, return aware UTC."""
    if not isinstance(v, datetime):
        return None
    return v.replace(tzinfo=timeutil.UTC) if v.tzinfo is None else v.astimezone(timeutil.UTC)


@dataclass(frozen=True)
class StageInfo:
    stage: str
    index: int
    since: datetime
    paused: bool = False
    inconsistent: list[str] = field(default_factory=list)       # earlier facts that are missing although a later one is set

    def stuck_for(self, now: datetime | None = None) -> float:
        """Seconds in this stage, on the (fast-forwardable) clock; never negative."""
        return max((_aware(now) or timeutil.now()) - self.since, timedelta(0)).total_seconds()


def get_stage(student: dict) -> StageInfo:
    facts = {}
    for name, f in STAGES:
        v = _aware(student.get(f))
        if f == "created_at" and v is None:                      # Triggered = the doc exists; fall back to its creation time
            v = student["_id"].generation_time if "_id" in student else timeutil.now()
        facts[f] = v
    furthest = max(i for i, (_, f) in enumerate(STAGES) if facts[f] is not None)
    name, f = STAGES[furthest]
    missing = [g for _, g in STAGES[:furthest] if facts[g] is None]
    return StageInfo(name, furthest, facts[f], bool(student.get("paused")), missing)


def stages_for(students: Iterable[dict]) -> list[StageInfo]:
    """Bulk helper for the admin list: pure over already-loaded docs (load them once with PROJECTION: no N+1)."""
    return [get_stage(s) for s in students]
