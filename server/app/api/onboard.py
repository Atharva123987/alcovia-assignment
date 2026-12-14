from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from ..services.links import resolve_link
from .admin_auth import templates

# Public parent-facing pages: NO admin auth. The token in the URL is the credential.
router = APIRouter()
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}


def _invalid(request: Request):
    # one fixed status + body for unknown / expired / replaced / malformed tokens
    return templates.TemplateResponse(request, "onboard_invalid.html", {}, status_code=404, headers=HEADERS)


@router.get("/onboard")
@router.get("/onboard/")
def onboard_missing_token(request: Request):
    return _invalid(request)


@router.get("/onboard/{token:path}")
async def onboard(request: Request, token: str):
    res = await run_in_threadpool(resolve_link, token)
    if res.status == "invalid":
        return _invalid(request)
    page = "onboard_form.html" if res.status == "valid" else "onboard_done.html"
    # only this student's own fields are passed to the template
    ctx = {"student_name": res.student["student_name"], "parent_name": res.student["parent_name"]}
    return templates.TemplateResponse(request, page, ctx, headers=HEADERS)
