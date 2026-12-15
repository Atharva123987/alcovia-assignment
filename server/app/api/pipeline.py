from collections import defaultdict

from fastapi import APIRouter, Depends

from ..core import timeutil
from ..core.security import require_admin
from ..db import get_db
from ..services import stage as stage_svc
from ..services.notify import attention_items
from ..services.settings import get_settings

router = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])


@router.get("/students/stages")
def student_stages():
    """Read-only data source for the pipeline page (task 24): every student's DERIVED stage, how long they have been
    in it, and why they need attention. Three queries in total, whatever the number of students."""
    now = timeutil.now()
    threshold = get_settings()["stuck_threshold_hours"] * 3600
    docs = list(get_db().students.find({}, stage_svc.PROJECTION).sort("_id", -1))
    problems = defaultdict(list)
    for item in attention_items():
        problems[item["student_id"]].append(item["problem"])
    rows, counts = [], {name: 0 for name, _ in stage_svc.STAGES}
    for s, info in zip(docs, stage_svc.stages_for(docs)):
        counts[info.stage] += 1
        stuck = info.stuck_for(now)
        rows.append({"student_id": str(s["_id"]), "student_name": s.get("student_name"), "parent_name": s.get("parent_name"),
                     "stage": info.stage, "stage_index": info.index, "stage_since": info.since.isoformat(), "stuck_for_seconds": int(stuck),
                     "stuck": info.stage != "Onboarded" and stuck > threshold, "paused": info.paused, "inconsistent": info.inconsistent,
                     "attention": sorted(set(problems.get(s["_id"], [])))})
    return {"students": rows, "counts": counts, "now": now.isoformat()}
