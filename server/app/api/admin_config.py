"""Admin HTML pages: settings editor (/admin/config), message-template editor (/admin/templates) and demo tools (/admin/demo).
The JSON settings API stays at /admin/settings (header auth, unchanged); the HTML form lives at /admin/config so the two
never collide. All validation lives in services (settings.update_settings, templates.validate_body); routes only translate."""

import re
import secrets

from bson import ObjectId
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core import timeutil
from ..core.security import require_admin_page
from ..services import app_events, engagement, payments, study_nudge
from ..services import settings as settings_svc
from ..services import templates as tpl
from ..workers import worker
from . import admin_history  # noqa: F401  (registers the `ist` Jinja filter)
from .admin_auth import templates
from .formutil import read_form

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin_page)])

SETTING_INFO = {
    "reminder_interval_hours": ("Reminder interval (hours)", "Gap between reminders to the parent and CRO. > 0 and <= 168."),
    "max_reminders": ("Max reminders", "Reminders per stage (form, install) before the single CRO escalation. 1-20."),
    "quiet_start": ("Quiet hours start (IST, HH:MM)", "No reminders from here; a due reminder is pushed to the end of quiet hours, never skipped."),
    "quiet_end": ("Quiet hours end (IST, HH:MM)", "Pushed reminders go out at this time. Must differ from the start; the window may cross midnight."),
    "link_ttl_hours": ("Onboarding link lifetime (hours)", "How long a parent's onboarding link works. > 0 and <= 720."),
    "inactivity_days": ("Inactivity days before nudging", "Consecutive days without a study log (counting today) before the student is nudged. 1 = from the first missed day. 1-365."),
    "study_nudge_time": ("Daily study nudge time (IST, HH:MM)", "When the daily check runs. Inside quiet hours it goes out at the end of quiet hours instead."),
    "study_parent_delay_hours": ("Parent nudge delay (hours)", "No study log this long after the student was nudged -> the parent is nudged (the same day). > 0 and <= 24."),
    "study_cro_after_days": ("CRO escalation after (missed days)", "Consecutive missed days (up to yesterday) before ONE CRO escalation per inactivity streak. 1-365."),
    "stuck_threshold_hours": ("Stuck threshold (hours)", "A student in one stage longer than this is listed as stuck. > 0 and <= 720."),
    "apk_url": ("App (APK) download URL", "http(s) link sent to parents and students."),
}
INT_RE, NUM_RE = re.compile(r"^-?\d+$"), re.compile(r"^-?\d*\.\d+$|^-?\d+\.\d*$")


def _parse(key: str, raw: str):
    """Text field -> the value update_settings validates. Unparseable text is passed on as-is so the service rejects it."""
    raw = (raw or "").strip()
    if key in ("quiet_start", "quiet_end", "apk_url"):
        return raw
    if INT_RE.fullmatch(raw):
        return int(raw)
    if NUM_RE.fullmatch(raw) and key not in settings_svc.INTS:
        f = float(raw)
        return int(f) if f.is_integer() else f
    return raw


def _settings_page(request, values, errors, saved=False, status=200):
    return templates.TemplateResponse(request, "settings.html", {"info": SETTING_INFO, "defaults": settings_svc.DEFAULTS, "v": values, "errors": errors, "saved": saved}, status_code=status)


@router.get("/config", response_class=HTMLResponse)
async def config_page(request: Request):
    cur = await run_in_threadpool(settings_svc.get_settings)
    return _settings_page(request, {k: str(v) for k, v in cur.items()}, {}, saved=request.query_params.get("saved") == "1")


@router.post("/config", response_class=HTMLResponse)
async def config_save(request: Request):
    form = await read_form(request)
    entered = {k: form.get(k, "") for k in SETTING_INFO if k in form}  # a field missing from the form keeps its stored value
    partial = {k: _parse(k, v) for k, v in entered.items()}
    try:
        await run_in_threadpool(settings_svc.update_settings, partial)
    except settings_svc.SettingsError as e:
        errors = {k: [p for p in e.problems if p.startswith(k) or f"'{k}'" in p] for k in SETTING_INFO}
        errors = {k: v for k, v in errors.items() if v}
        general = [p for p in e.problems if not any(p in v for v in errors.values())]
        return _settings_page(request, entered, errors | ({"_": general} if general else {}), status=400)
    return RedirectResponse("/admin/config?saved=1", status_code=303)


# ---------- templates ----------
def _not_found(request):
    return templates.TemplateResponse(request, "not_found.html", {}, status_code=404)


@router.get("/templates", response_class=HTMLResponse)
async def templates_list(request: Request):
    return templates.TemplateResponse(request, "templates_list.html", {"rows": await run_in_threadpool(tpl.list_templates)})


def _edit_page(request, t, body, problems=(), preview=None, flash=None, status=200):
    return templates.TemplateResponse(
        request, "template_edit.html", {"t": t, "body": body, "problems": list(problems), "preview": preview, "flash": flash, "max_len": tpl.MAX_BODY}, status_code=status
    )


@router.get("/templates/{key}", response_class=HTMLResponse)
async def template_page(request: Request, key: str):
    t = await run_in_threadpool(tpl.get_template, key)
    if t is None:
        return _not_found(request)
    flash = {"saved": "Saved. The NEXT message of this kind uses the new text; messages already sent are unchanged.", "reset": "Reset to the default text."}.get(request.query_params.get("flash"))
    return _edit_page(request, t, t["body"], flash=flash)


@router.post("/templates/{key}", response_class=HTMLResponse)
async def template_action(request: Request, key: str):
    t = await run_in_threadpool(tpl.get_template, key)
    if t is None:
        return _not_found(request)
    form = await read_form(request)
    action, body = form.get("action", "save"), form.get("body", "")
    if action == "reset":
        await run_in_threadpool(tpl.reset_template, key)
        return RedirectResponse(f"/admin/templates/{key}?flash=reset", status_code=303)
    problems = tpl.validate_body(key, body)
    if action == "preview":  # never saves
        return _edit_page(request, t, body, problems, preview=None if problems else tpl.preview(body))
    if problems:
        return _edit_page(request, t, body, problems, status=400)
    await run_in_threadpool(tpl.save_template, key, body)
    return RedirectResponse(f"/admin/templates/{key}?flash=saved", status_code=303)


# ---------- demo tools ----------
def _demo(request, message=None, ok=True, student_id=None, status=200, form=None):
    now = timeutil.now()
    return templates.TemplateResponse(
        request,
        "demo.html",
        {
            "now_ist": timeutil.fmt_ist(now),
            "real_ist": timeutil.fmt_ist(timeutil.real_now()),
            "offset_ms": timeutil.get_offset_ms(),
            "message": message,
            "ok": ok,
            "student_id": student_id,
            "payment_id": f"pay_{secrets.token_hex(7)}",
            "f": form or {"parent_name": "Demo Parent", "parent_phone": "+919811112345", "parent_email": "demo.parent@example.com", "student_name": "Demo Student", "student_phone": ""},
        },
        status_code=status,
    )


@router.get("/demo", response_class=HTMLResponse)
async def demo_page(request: Request):
    return _demo(request)


@router.post("/demo/clock", response_class=HTMLResponse)
async def demo_clock(request: Request):
    form = await read_form(request)
    if form.get("action") == "reset":
        timeutil.reset()
        return _demo(request, "Clock reset to real time.")
    try:
        hours = float(form.get("hours", ""))
        if not 0 < hours <= 24 * 365:
            raise ValueError
    except ValueError:
        return _demo(request, "Choose a number of hours between 0 and 8760.", ok=False, status=400)
    timeutil.advance(hours)
    return _demo(request, f"Advanced the app clock by {hours:g}h.")


@router.post("/demo/payment", response_class=HTMLResponse)
async def demo_payment(request: Request):
    form = await read_form(request)
    f = {k: (form.get(k) or "").strip() for k in ("parent_name", "parent_phone", "parent_email", "student_name", "student_phone")}
    pid = form.get("payment_id", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{6,40}", pid):
        return _demo(request, "This form expired. Please resubmit.", ok=False, status=400, form=f)
    out = await run_in_threadpool(payments.simulate_payment, pid, **f)
    if out["webhook_status"] != 200:
        return _demo(request, f"Payment rejected ({out['webhook_status']}): {out['result']}", ok=False, status=400, form=f)
    sid = out["result"].get("student_id")
    return _demo(request, "Payment already processed: same student returned." if out["result"].get("duplicate") else "Payment captured: student created.", student_id=sid, form=f)


@router.post("/demo/first-login", response_class=HTMLResponse)
async def demo_first_login(request: Request):
    sid = ((await read_form(request)).get("student_id") or "").strip()
    if len(sid) != 24 or not ObjectId.is_valid(sid):
        return _demo(request, "That is not a valid student id.", ok=False, status=400)
    try:
        r = await run_in_threadpool(app_events.record_first_login, ObjectId(sid), "admin-simulated")
    except LookupError:
        return _demo(request, "Unknown student.", ok=False, status=404)
    return _demo(request, "First login recorded." if r.get("first_login") else "Already logged in earlier (first login time kept).", student_id=sid)


@router.post("/demo/worker", response_class=HTMLResponse)
async def demo_worker(request: Request):
    n = await run_in_threadpool(worker.tick)
    return _demo(request, f"Worker ran {n} due job(s).")


@router.post("/demo/study-log", response_class=HTMLResponse)
async def demo_study_log(request: Request):
    sid = ((await read_form(request)).get("student_id") or "").strip()
    if len(sid) != 24 or not ObjectId.is_valid(sid):
        return _demo(request, "That is not a valid student id.", ok=False, status=400)
    try:
        r = await run_in_threadpool(engagement.record_study_log, ObjectId(sid))
    except LookupError:
        return _demo(request, "Unknown student.", ok=False, status=404)
    except engagement.NotLoggedIn:
        return _demo(request, "That student has not logged in to the app yet.", ok=False, status=403)
    return _demo(request, f"Study log recorded for {r['date']}." if r["logged"] else f"Already logged today ({r['date']}).", student_id=sid)


@router.post("/demo/study-nudges", response_class=HTMLResponse)
async def demo_study_nudges(request: Request):
    """Runs the same daily check immediately. Safe: every message has an idempotency key, so it never double-sends today."""
    c = await run_in_threadpool(study_nudge.run_daily)
    return _demo(request, "Study nudges ran: " + ", ".join(f"{k} {v}" for k, v in c.items()))
