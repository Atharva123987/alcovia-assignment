"""Admin per-student actions: pause / resume automation, resend the current step. HTML forms redirect back to the student
page with a flash code; JSON twins return the result. Both need admin auth (cookie for pages, header for the API)."""
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.security import require_admin, require_admin_page
from ..services import admin_actions as svc
from .admin_auth import templates
from .formutil import read_form

page_router = APIRouter(prefix="/admin/students", dependencies=[Depends(require_admin_page)])
api = APIRouter(prefix="/admin/api/students", dependencies=[Depends(require_admin)])
FLASH = {"paused", "resumed", "resent", "nochange", "nothing", "already", "error"}


def _oid(v: str):
    return ObjectId(v) if isinstance(v, str) and len(v) == 24 and ObjectId.is_valid(v) else None


def _run(fn, sid, *args):
    """-> (result dict, None) or (None, error text); LookupError escapes as 404."""
    try:
        return fn(sid, *args), None
    except svc.ActionError as e:
        return None, str(e)


def _flash(result: dict) -> str:
    if result["changed"]:
        return "resent" if "sent" in result else ("paused" if result["paused"] else "resumed")
    msg = result["message"]
    return "already" if msg.startswith("Already resent") else ("nothing" if msg.startswith("Nothing") else "nochange")


async def _page_action(request: Request, student_id: str, fn, with_token=False):
    sid = _oid(student_id)
    if sid is None:
        return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)
    args = []
    if with_token:
        args.append((await read_form(request)).get("click_token") or None)
        if args[0] is None:
            args[0] = "missing"                          # a form without a token is not a rendered page: refuse below
            return RedirectResponse(f"/admin/students/{student_id}?flash=error", status_code=303)
    try:
        result, err = await run_in_threadpool(_run, fn, sid, *args)
    except LookupError:
        return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)
    if err:
        return RedirectResponse(f"/admin/students/{student_id}?flash=error", status_code=303)
    n = f"&n={result['sent']}" if "sent" in result and result["changed"] else ""
    return RedirectResponse(f"/admin/students/{student_id}?flash={_flash(result)}{n}", status_code=303)


@page_router.post("/{student_id}/pause", response_class=HTMLResponse)
async def pause_page(request: Request, student_id: str):
    return await _page_action(request, student_id, svc.pause)


@page_router.post("/{student_id}/resume", response_class=HTMLResponse)
async def resume_page(request: Request, student_id: str):
    return await _page_action(request, student_id, svc.resume)


@page_router.post("/{student_id}/resend", response_class=HTMLResponse)
async def resend_page(request: Request, student_id: str):
    return await _page_action(request, student_id, svc.resend, with_token=True)


async def _api_action(student_id: str, fn, *args):
    sid = _oid(student_id)
    if sid is None:
        raise HTTPException(404, "Unknown student")
    try:
        result, err = await run_in_threadpool(_run, fn, sid, *args)
    except LookupError:
        raise HTTPException(404, "Unknown student")
    if err:
        raise HTTPException(422, err)
    return result


@api.post("/{student_id}/pause")
async def pause_api(student_id: str):
    return await _api_action(student_id, svc.pause)


@api.post("/{student_id}/resume")
async def resume_api(student_id: str):
    return await _api_action(student_id, svc.resume)


@api.post("/{student_id}/resend")
async def resend_api(student_id: str, request: Request):
    try:
        token = (await request.json()).get("click_token")
    except Exception:
        token = None
    if token is not None and not isinstance(token, str):
        raise HTTPException(422, "click_token must be a string")
    try:
        return await _api_action(student_id, svc.resend, token)
    except HTTPException:
        raise
