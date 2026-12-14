import hmac
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException

from . import db
from .config import admin_password


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()  # indexes + seed; raises DatabaseUnavailable with a clear message if Mongo is down
    yield
    db.close()


app = FastAPI(title="Alcovia onboarding engine", lifespan=lifespan)


def require_admin(x_admin_password: str | None = Header(default=None)):
    """Single shared admin password (env ADMIN_PASSWORD), sent in the X-Admin-Password header."""
    if not x_admin_password or not hmac.compare_digest(x_admin_password.encode(), admin_password().encode()):
        raise HTTPException(status_code=401, detail="Admin password required")


@app.get("/health")
def health():
    db.get_db().command("ping")
    return {"status": "ok"}


@app.get("/admin/ping", dependencies=[Depends(require_admin)])
def admin_ping():
    return {"admin": True}
