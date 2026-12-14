from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ..core import security
from .formutil import read_form

router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


@router.get("/login")
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login")
async def login(request: Request):
    form = await read_form(request)
    if not security.password_ok(form.get("password")):
        return templates.TemplateResponse(request, "login.html", {"error": "Wrong password"}, status_code=401)
    resp = RedirectResponse("/admin/trials/new", status_code=303)  # fixed target: no open redirect
    resp.set_cookie(security.SESSION_COOKIE, security.issue_session(), max_age=security.SESSION_TTL_SECONDS, httponly=True,
                    samesite="strict", secure=request.url.scheme == "https", path="/admin")
    return resp


@router.post("/logout")
def logout():
    resp = RedirectResponse("/admin/login", status_code=303)
    resp.delete_cookie(security.SESSION_COOKIE, path="/admin")
    return resp
