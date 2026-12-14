import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import db
from .api import admin, admin_auth, clock, dev, health, trials, webhooks
from .services import notify  # noqa: F401  (registers the "notify" job handler)
from .core.config import worker_enabled
from .workers import worker


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # indexes + seed; raises DatabaseUnavailable with a clear message if Mongo is down
    task = asyncio.create_task(worker.run_forever()) if worker_enabled() else None
    yield
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    db.close()


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)
app.include_router(health.router)
app.include_router(admin.router)
app.include_router(clock.router)
app.include_router(webhooks.router)
app.include_router(dev.router)
app.include_router(admin_auth.router)
app.include_router(trials.router)


@app.exception_handler(RequestValidationError)
async def validation_error(_req: Request, exc: RequestValidationError):
    # Drop echoed `input` (can hold NaN/inf, which JSON can't encode) so bad input always yields a clean 422.
    errs = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errs})
