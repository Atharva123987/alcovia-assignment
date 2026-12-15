from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator

from ..core.security import require_app_secret
from ..services import app_events

# The Expo app's endpoints: authenticated by the shared app secret (NOT the admin password).
router = APIRouter(prefix="/api/app", dependencies=[Depends(require_app_secret)])


class AppCall(BaseModel):
    student_id: str
    device: str | None = Field(default=None, max_length=200)   # optional device info, stored as given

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
        raise HTTPException(status_code=404, detail="Unknown student")


@router.post("/first-login")
async def first_login(body: AppCall):
    return await _call(app_events.record_first_login, body)


@router.post("/installed")
async def installed(body: AppCall):
    return await _call(app_events.record_installed, body)
