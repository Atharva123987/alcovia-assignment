import hmac

from fastapi import Header, HTTPException

from .config import admin_password


def require_admin(x_admin_password: str | None = Header(default=None)):
    """Single shared admin password (env ADMIN_PASSWORD), sent in the X-Admin-Password header."""
    if not x_admin_password or not hmac.compare_digest(x_admin_password.encode(), admin_password().encode()):
        raise HTTPException(status_code=401, detail="Admin password required")
