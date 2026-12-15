from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.security import require_admin, require_admin_page
from ..services.pipeline import STAGE_NAMES, build_pipeline
from .admin_auth import templates

router = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])
page_router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin_page)])


@router.get("/students/stages")
async def student_stages(request: Request):
    """JSON twin of the /admin page: same service, same filters (stage, attention, stuck, q, sort, page)."""
    return await run_in_threadpool(build_pipeline, dict(request.query_params))


@page_router.get("", response_class=HTMLResponse)
async def pipeline_page(request: Request):
    data = await run_in_threadpool(build_pipeline, dict(request.query_params))
    f = data["filters"]

    def link(**over):
        q = {
            "stage": f["stage"],
            "attention": "1" if f["attention"] else None,
            "stuck": "1" if f["stuck"] else None,
            "q": f["q"] or None,
            "sort": f["sort"] if f["sort"] != "stuck" else None,
            "page": None,
        } | over
        qs = urlencode({k: v for k, v in q.items() if v})
        return "/admin" + (f"?{qs}" if qs else "")

    return templates.TemplateResponse(request, "pipeline.html", {"d": data, "f": f, "stages": STAGE_NAMES, "link": link})


@page_router.get("/")
def pipeline_slash():
    return RedirectResponse("/admin", status_code=303)
