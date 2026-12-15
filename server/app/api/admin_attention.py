from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from ..core.security import require_admin, require_admin_page
from ..services.attention import PROBLEMS, build_attention
from .admin_auth import templates

page_router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin_page)])
api = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])


@page_router.get("/attention", response_class=HTMLResponse)
async def attention_page(request: Request):
    d = await run_in_threadpool(build_attention, dict(request.query_params))

    def link(**over):
        q = {"reason": d["reason"]} | over
        qs = urlencode({k: v for k, v in q.items() if v})
        return "/admin/attention" + (f"?{qs}" if qs else "")

    return templates.TemplateResponse(request, "attention.html", {"d": d, "problems": PROBLEMS, "link": link})


@api.get("/attention")
async def api_attention(request: Request):
    return await run_in_threadpool(build_attention, dict(request.query_params))
