from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import db
from .api import admin, health


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # indexes + seed; raises DatabaseUnavailable with a clear message if Mongo is down
    yield
    db.close()


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)
app.include_router(health.router)
app.include_router(admin.router)
