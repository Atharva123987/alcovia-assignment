import asyncio
import logging
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import db
from .api import (
    admin,
    admin_actions,
    admin_attention,
    admin_auth,
    admin_config,
    admin_history,
    admin_questions,
    app_api,
    app_onboarding,
    clock,
    dev,
    health,
    onboard,
    pipeline,
    settings,
    trials,
    webhooks,
)
from .core.config import cors_origins, worker_enabled
from .services import app_link, form_reminders, install_reminders, notify, onboarding_link, reminders, study_nudge  # noqa: F401  (register the job handlers)
from .workers import worker


class RedactOnboardTokens(logging.Filter):
    """Onboarding tokens live in the URL path; keep them out of uvicorn's access log."""

    _rx = re.compile(r"(/onboard/)[^\s?\"]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._rx.sub(r"\1[redacted]", a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(RedactOnboardTokens())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # indexes + seed; raises DatabaseUnavailable with a clear message if Mongo is down
    if worker_enabled():
        study_nudge.ensure_daily_job()  # the recurring daily study check: one pending job, idempotent across restarts
    task = asyncio.create_task(worker.run_forever()) if worker_enabled() else None
    yield
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    db.close()


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)
if cors_origins():  # off by default; explicit origins only, never "*", no credentials
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_credentials=False, allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["X-App-Secret", "Content-Type"])
app.include_router(health.router)
app.include_router(admin.router)
app.include_router(clock.router)
app.include_router(webhooks.router)
app.include_router(dev.router)
app.include_router(admin_auth.router)
app.include_router(trials.router)
app.include_router(onboard.router)
app.include_router(settings.router)
app.include_router(app_api.router)
app.include_router(app_onboarding.router)
app.include_router(pipeline.router)
app.include_router(pipeline.page_router)
app.include_router(admin_config.router)
app.include_router(admin_actions.page_router)
app.include_router(admin_actions.api)
app.include_router(admin_attention.page_router)
app.include_router(admin_attention.api)
app.include_router(admin_history.page_router)
app.include_router(admin_history.api)
app.include_router(admin_questions.router)
app.include_router(admin_questions.api)


@app.exception_handler(RequestValidationError)
async def validation_error(_req: Request, exc: RequestValidationError):
    # Drop echoed `input` (can hold NaN/inf, which JSON can't encode) so bad input always yields a clean 422.
    errs = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errs})
