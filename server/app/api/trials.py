import re
import secrets

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..core.security import require_admin_page
from ..services.contacts import clean_email, clean_phone
from ..services.enrollment import EnrollmentError, enroll_student
from .admin_auth import templates
from .formutil import read_form

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin_page)])
FIELDS = ("parent_name", "parent_phone", "parent_email", "student_name", "student_phone")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _form(request: Request, values: dict, errors: dict, token: str, status: int = 200):
    return templates.TemplateResponse(request, "trial_form.html", {"v": values, "errors": errors, "token": token}, status_code=status)


@router.get("/trials/new")
def new_trial(request: Request):
    # a fresh token per render: every render is one "grant attempt"
    return _form(request, {}, {}, secrets.token_urlsafe(16))


def _validate(form: dict) -> tuple[dict, dict]:
    v = {f: (form.get(f) or "").strip() for f in FIELDS}
    errors = {}
    if not v["parent_name"]:
        errors["parent_name"] = "Parent name is required"
    if not v["student_name"]:
        errors["student_name"] = "Student name is required"
    if not v["parent_phone"] and not v["parent_email"]:
        errors["parent_phone"] = "Enter a parent phone or email (at least one)"
    if v["parent_phone"] and not clean_phone(v["parent_phone"]):
        errors["parent_phone"] = "Phone looks invalid (10-15 digits, optional +)"
    if v["parent_email"] and not clean_email(v["parent_email"]):
        errors["parent_email"] = "Email looks invalid"
    if v["student_phone"] and not clean_phone(v["student_phone"]):  # optional, but must be valid if given
        errors["student_phone"] = "Phone looks invalid (10-15 digits, optional +)"
    return v, errors


@router.post("/trials", response_class=HTMLResponse)
async def grant_trial(request: Request):
    form = await read_form(request)
    token = form.get("token", "")
    values, errors = _validate(form)
    if not TOKEN.fullmatch(token):
        return _form(request, values, {"_": "This form expired or is invalid. Please resubmit."}, secrets.token_urlsafe(16), 400)
    if errors:  # same token is kept so fixing and resubmitting is still one attempt; nothing was created
        return _form(request, values, errors, token, 400)
    try:
        result = await run_in_threadpool(
            enroll_student,
            "trial",
            f"trial:{token}",
            {"name": values["parent_name"], "phone": clean_phone(values["parent_phone"]), "email": clean_email(values["parent_email"])},
            {"name": values["student_name"], "phone": clean_phone(values["student_phone"])},
        )
    except EnrollmentError as e:  # defensive: validation above should already have caught it
        return _form(request, values, {"_": str(e)}, token, 400)
    return templates.TemplateResponse(request, "trial_done.html", {"student": result.student, "already": not result.created})
