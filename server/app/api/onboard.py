from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from ..services import onboarding_form as F
from ..services.links import resolve_link
from .admin_auth import templates
from .formutil import read_form

# Public parent-facing pages: NO admin auth. The token in the URL is the credential.
router = APIRouter()
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
MAX_BODY = 20_000  # bytes; the real form is a few hundred


def _invalid(request: Request):
    # one fixed status + body for unknown / expired / replaced / malformed tokens (GET and POST alike)
    return templates.TemplateResponse(request, "onboard_invalid.html", {}, status_code=404, headers=HEADERS)


def _done(request: Request, student: dict):
    return templates.TemplateResponse(request, "onboard_done.html",
                                      {"student_name": student["student_name"], "parent_name": student["parent_name"]}, headers=HEADERS)


def _form(request: Request, student: dict, values: dict, errors: dict, status: int = 200):
    # only this student's own fields are passed to the template
    ctx = {"student_name": student["student_name"], "parent_name": student["parent_name"], "v": values, "errors": errors, "languages": F.LANGUAGES}
    return templates.TemplateResponse(request, "onboard_form.html", ctx, status_code=status, headers=HEADERS)


def _prefill(student: dict) -> dict:
    return {k: student.get(k) or "" for k in ("parent_name", "student_name", "student_phone", "preferred_language")}


@router.get("/onboard")
@router.get("/onboard/")
@router.post("/onboard")
@router.post("/onboard/")
def onboard_missing_token(request: Request):
    return _invalid(request)


@router.get("/onboard/{token:path}")
async def onboard(request: Request, token: str):
    res = await run_in_threadpool(resolve_link, token)
    if res.status == "invalid":
        return _invalid(request)
    if res.status == "used" or res.student.get("form_completed_at"):
        await run_in_threadpool(F.finish, res)           # repairs a crash between "form saved" and "job queued"
        return _done(request, res.student)
    return _form(request, res.student, _prefill(res.student), {})


@router.post("/onboard/{token:path}")
async def submit(request: Request, token: str):
    res = await run_in_threadpool(resolve_link, token)
    if res.status == "invalid":
        return _invalid(request)
    if res.status == "used" or res.student.get("form_completed_at"):   # double click / refresh / already done: first values stay
        await run_in_threadpool(F.finish, res)
        return _done(request, res.student)
    form = await read_form(request) if len(await request.body()) <= MAX_BODY else {}
    values, errors = F.validate(form)
    if not form:
        errors = {"_": "That submission was empty or too large. Please fill in the form again."}
    if errors:                                               # nothing is saved and the link stays usable
        shown = {k: (form.get(k) or "").strip() for k in ("parent_name", "student_name", "student_phone", "preferred_language")}
        return _form(request, res.student, shown, errors, 400)
    _, stored = await run_in_threadpool(F.submit_form, res, values)   # shows what was actually saved (first submit wins)
    return _done(request, stored)
