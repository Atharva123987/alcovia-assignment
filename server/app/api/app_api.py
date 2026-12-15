from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator

from ..core.security import require_app_secret
from ..services import app_events, engagement

# The Expo app's endpoints: authenticated by the shared app secret (NOT the admin password).
router = APIRouter(prefix="/api/app", dependencies=[Depends(require_app_secret)])


class AppCall(BaseModel):
    student_id: str
    device: str | None = Field(default=None, max_length=200)  # optional device info, stored as given

    @field_validator("student_id")
    @classmethod
    def valid_id(cls, v: str) -> str:
        if not ObjectId.is_valid(v) or len(v) != 24:
            raise ValueError("student_id is not valid")
        return v


async def _call(fn, body: AppCall):
    try:
        return await run_in_threadpool(fn, ObjectId(body.student_id), body.device)
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown student") from None


@router.post("/first-login")
async def first_login(body: AppCall):
    return await _call(app_events.record_first_login, body)


@router.post("/installed")
async def installed(body: AppCall):
    return await _call(app_events.record_installed, body)


class StudyLog(BaseModel):
    student_id: str
    note: str | None = Field(default=None, max_length=500)  # a date is NOT accepted: the server decides the IST day

    model_config = {"extra": "forbid"}

    @field_validator("student_id")
    @classmethod
    def valid_id(cls, v: str) -> str:
        if not ObjectId.is_valid(v) or len(v) != 24:
            raise ValueError("student_id is not valid")
        return v


@router.post("/study-log")
async def study_log(body: StudyLog):
    """One study log per student per IST day (a repeat the same day is a no-op). Students who never logged in get 403."""
    try:
        return await run_in_threadpool(engagement.record_study_log, ObjectId(body.student_id), body.note)
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown student") from None
    except engagement.NotLoggedIn as e:
        raise HTTPException(status_code=403, detail=str(e)) from None
