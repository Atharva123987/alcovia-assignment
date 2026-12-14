from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, model_validator

from ..core import timeutil
from ..core.security import require_admin

router = APIRouter(prefix="/admin/clock", dependencies=[Depends(require_admin)])


class Advance(BaseModel):
    hours: float = Field(0, ge=0, le=24 * 3650, allow_inf_nan=False)
    minutes: float = Field(0, ge=0, le=60 * 24 * 3650, allow_inf_nan=False)

    @model_validator(mode="after")
    def positive_total(self):
        if round(self.hours * 3_600_000 + self.minutes * 60_000) < 1:  # < 1 ms would be a no-op
            raise ValueError("advance must be at least 1 millisecond")
        return self


def _state():
    n = timeutil.now()
    return {"offset_ms": timeutil.get_offset_ms(), "now_utc": n.isoformat(), "now_ist": timeutil.fmt_ist(n)}


@router.get("")
def get_clock():
    return _state()


@router.post("/advance")
def advance(body: Advance):
    timeutil.advance(body.hours, body.minutes)
    return _state()


@router.post("/reset")
def reset():
    timeutil.reset()
    return _state()
