"""Admin: per-student notification history + global outbox (HTML) and thin read-only JSON twins."""
from urllib.parse import urlencode

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..core.security import require_admin, require_admin_page
from ..services import history
from .admin_auth import templates

page_router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin_page)])
api = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])
templates.env.filters["ist"] = history.ist


FLASH = {"paused": "Paused: reminders and nudges will not send until you resume",
         "resumed": "Resumed: the next reminder is scheduled (see Upcoming jobs)",
         "resent": "Resent: {n} message(s) queued",
         "nochange": "Nothing changed (already in that state)",
         "nothing": "Nothing to resend for this stage",
         "already": "Already resent: that click was handled once. Reload the page to resend again",
         "error": "Could not do that: the student has no contact to send to, or the form was invalid"}


def _oid(v: str):
    return ObjectId(v) if isinstance(v, str) and len(v) == 24 and ObjectId.is_valid(v) else None


def _not_found(request):
    return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)


@page_router.get("/students/{student_id}", response_class=HTMLResponse)
async def student_page(request: Request, student_id: str):
    sid = _oid(student_id)
    data = await run_in_threadpool(history.student_history, sid, request.query_params.get("order", "asc")) if sid else None
    if data is None:
        return _not_found(request)
    from ..services.admin_actions import new_click_token
    flash = request.query_params.get("flash")
    try:
        n = max(min(int(request.query_params.get("n", 0)), 99), 0)
    except ValueError:
        n = 0
    msg = FLASH.get(flash, "").replace("{n}", str(n))
    return templates.TemplateResponse(request, "student_detail.html", {"d": data, "s": data["student"], "base": f"/admin/students/{student_id}",
                                      "click_token": new_click_token(), "flash": msg, "flash_error": flash == "error"})


@page_router.get("/outbox", response_class=HTMLResponse)
async def outbox_page(request: Request):
    data = await run_in_threadpool(history.outbox_page, dict(request.query_params))
    f = data["filters"]

    def link(**over):
        q = {k: v for k, v in f.items() if v and k != "page"} | over
        qs = urlencode({k: v for k, v in q.items() if v})
        return "/admin/outbox" + (f"?{qs}" if qs else "")

    return templates.TemplateResponse(request, "outbox.html", {"d": data, "f": f, "link": link, "statuses": history.STATUSES})


@api.get("/students/{student_id}/notifications")
async def api_student(student_id: str, order: str = "asc"):
    sid = _oid(student_id)
    data = await run_in_threadpool(history.student_history, sid, order) if sid else None
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown student")
    return data


@api.get("/outbox")
async def api_outbox(request: Request):
    return await run_in_threadpool(history.outbox_page, dict(request.query_params))
