"""Admin question-tree editor (server-rendered) + a thin JSON API. ALL validation lives in services/question_tree.py;
this layer only turns form text into a node dict (json.loads, 'value|label' lines, int) and shows errors inline.
CSRF: like the other admin forms, protection is the SameSite=Strict HttpOnly session cookie (no per-form token)."""

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.security import require_admin, require_admin_page
from ..services import question_engine as qe
from ..services import question_tree as qt
from .admin_auth import templates
from .formutil import read_form

router = APIRouter(prefix="/admin/questions", dependencies=[Depends(require_admin_page)])
api = APIRouter(prefix="/admin/api/questions", dependencies=[Depends(require_admin)])


def summarize(cond) -> str:
    """Human-readable one-liner for a stored condition (display only)."""
    if cond is None:
        return ""
    try:
        if "q" in cond:
            op = {"eq": "=", "ne": "!=", "in": "in", "not_in": "not in"}.get(cond["op"])
            return f"{cond['q']} {op} {cond.get('value')}" if op else f"{cond['q']} {cond['op'].replace('_', ' ')}"
        ((k, sub),) = cond.items()
        if k == "not":
            return f"not ({summarize(sub)})"
        return "(" + f" {k} ".join(summarize(s) for s in sub) + ")"
    except Exception:
        return "(unreadable condition)"


templates.env.filters["cond"] = summarize


def _pretty(cond) -> str:
    return "" if cond is None else json.dumps(cond, indent=1)


def parse_form(form: dict) -> dict:
    """Form text -> node dict. Only PARSING errors are raised here (as TreeError); every rule is qt.upsert_node's."""

    def cond(name):
        raw = (form.get(name) or "").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as e:
            raise qt.TreeError(f"{name} is not valid JSON: {e}") from None

    options = []
    for line in (form.get("options") or "").splitlines():
        if line.strip():
            value, sep, label = line.partition("|")
            if not sep:
                raise qt.TreeError(f"option line {line.strip()!r} must look like value|Label")
            options.append({"value": value.strip(), "label": label.strip()})
    try:
        order = int((form.get("order") or "").strip())
    except ValueError:
        raise qt.TreeError("order must be a whole number") from None
    return {
        "key": (form.get("key") or "").strip(),
        "text": (form.get("text") or "").strip(),
        "type": form.get("type") or "",
        "options": options,
        "show_if": cond("show_if"),
        "exclude_if": cond("exclude_if"),
        "order": order,
        "active": form.get("active") == "on",
    }


def _values_from_node(n: dict) -> dict:
    return {
        "key": n["key"],
        "text": n["text"],
        "type": n["type"],
        "order": n["order"],
        "active": n.get("active", True),
        "options": "\n".join(f"{o['value']}|{o['label']}" for o in n.get("options", [])),
        "show_if": _pretty(n.get("show_if")),
        "exclude_if": _pretty(n.get("exclude_if")),
    }


def _help(nodes):
    return [{"key": n["key"], "values": [o["value"] for o in n.get("options", [])]} for n in nodes]


def _editor(request, values, error, status=200, is_new=False):
    key = values.get("key", "")
    return templates.TemplateResponse(
        request,
        "question_edit.html",
        {"v": values, "error": error, "is_new": is_new, "types": qt.TYPES, "help": _help(qt.list_nodes()), "answered": 0 if is_new else qt.answered_count(key)},
        status_code=status,
    )


def _list(request, error=None, status=200):
    nodes = qt.list_nodes()
    return templates.TemplateResponse(request, "questions.html", {"nodes": nodes, "error": error, "refs": {n["key"]: qt.referenced_by(n["key"], nodes) for n in nodes}}, status_code=status)


@router.get("", response_class=HTMLResponse)
async def list_page(request: Request):
    return await run_in_threadpool(_list, request)


@router.get("/new", response_class=HTMLResponse)
async def new_page(request: Request):
    nodes = qt.list_nodes()
    order = (nodes[-1]["order"] + 10) if nodes else 10
    return await run_in_threadpool(_editor, request, {"key": "", "text": "", "type": "single_choice", "order": order, "active": True, "options": "", "show_if": "", "exclude_if": ""}, None, 200, True)


@router.get("/preview", response_class=HTMLResponse)
async def preview(request: Request):
    """Read-only dry run with the pure engine core: pick answers, see which questions would be shown / next."""

    def build():
        nodes = qt.list_nodes()
        answers = {k[2:]: v for k, v in request.query_params.items() if k.startswith("a_") and v}
        by = {n["key"]: n for n in nodes}
        answers = {k: ([v] if by[k]["type"] == "multi_choice" else v) for k, v in answers.items() if k in by and by[k]["type"] != "text"}
        a = qe.analyse(nodes, answers)
        rows = [
            {"n": n, "eligible": n["key"] in a["eligible"], "answer": a["effective"].get(n["key"]), "next": a["next"] is not None and a["next"]["key"] == n["key"]}
            for n in nodes
            if n.get("active", True)
        ]
        return templates.TemplateResponse(request, "question_preview.html", {"rows": rows, "done": a["next"] is None})

    return await run_in_threadpool(build)


@router.get("/{key}", response_class=HTMLResponse)
async def edit_page(request: Request, key: str):
    def build():
        n = next((x for x in qt.list_nodes() if x["key"] == key), None)
        if n is None:
            raise HTTPException(status_code=404, detail="Unknown question")
        return _editor(request, _values_from_node(n), None)

    return await run_in_threadpool(build)


@router.post("", response_class=HTMLResponse)
async def save(request: Request):
    form = await read_form(request)
    is_new = form.get("mode") == "new"
    values = {k: form.get(k, "") for k in ("key", "text", "type", "order", "options", "show_if", "exclude_if")} | {"active": form.get("active") == "on"}

    def work():
        try:
            doc = parse_form(form)
            if is_new and any(n["key"] == doc["key"] for n in qt.list_nodes()):
                raise qt.TreeError(f"a question with key {doc['key']!r} already exists (open it from the list to edit)")
            if not is_new and not any(n["key"] == doc["key"] for n in qt.list_nodes()):
                raise qt.TreeError(f"unknown question {doc['key']!r}")
            qt.upsert_node(doc)
        except qt.TreeError as e:
            return _editor(request, values, str(e), 400, is_new)
        return RedirectResponse("/admin/questions", status_code=303)

    return await run_in_threadpool(work)


@router.post("/{key}/delete", response_class=HTMLResponse)
async def delete(request: Request, key: str):
    def work():
        try:
            if not qt.delete_node(key):
                raise HTTPException(status_code=404, detail="Unknown question")
        except qt.TreeError as e:
            return _list(request, str(e), 409)
        return RedirectResponse("/admin/questions", status_code=303)

    return await run_in_threadpool(work)


@router.post("/{key}/move", response_class=HTMLResponse)
async def move(request: Request, key: str):
    form = await read_form(request)

    def work():
        try:
            qt.move_node(key, form.get("direction", ""))
        except qt.TreeError as e:
            return _list(request, str(e), 400)
        return RedirectResponse("/admin/questions", status_code=303)

    return await run_in_threadpool(work)


# ---------- JSON API (scripts/tests) ----------
def _json(n: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in n.items() if k != "_id"}


@api.get("")
async def api_list():
    return {"questions": [_json(n) for n in await run_in_threadpool(qt.list_nodes)]}


@api.put("/{key}")
async def api_put(key: str, body: dict):
    if body.get("key", key) != key:
        raise HTTPException(status_code=400, detail="key in the body must match the URL")
    try:
        return _json(await run_in_threadpool(qt.upsert_node, {**body, "key": key}))
    except qt.TreeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@api.delete("/{key}")
async def api_delete(key: str):
    try:
        deleted = await run_in_threadpool(qt.delete_node, key)
    except qt.TreeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    if not deleted:
        raise HTTPException(status_code=404, detail="Unknown question")
    return {"deleted": key}
