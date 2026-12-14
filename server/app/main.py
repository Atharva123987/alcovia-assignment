from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import db
from .api import admin, clock, health


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # indexes + seed; raises DatabaseUnavailable with a clear message if Mongo is down
    yield
    db.close()


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)
app.include_router(health.router)
app.include_router(admin.router)
app.include_router(clock.router)


@app.exception_handler(RequestValidationError)
async def validation_error(_req: Request, exc: RequestValidationError):
    # Drop echoed `input` (can hold NaN/inf, which JSON can't encode) so bad input always yields a clean 422.
    errs = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errs})
