import hmac

from fastapi import Header, HTTPException

from .config import admin_password, app_shared_secret


def require_admin(x_admin_password: str | None = Header(default=None)):
    """Single shared admin password (env ADMIN_PASSWORD), sent in the X-Admin-Password header."""
    if not x_admin_password or not hmac.compare_digest(x_admin_password.encode(), admin_password().encode()):
        raise HTTPException(status_code=401, detail="Admin password required")


def require_app_secret(x_app_secret: str | None = Header(default=None)):
    """The student app's endpoints: a separate shared secret (header X-App-Secret). The admin password does not work here."""
    if not x_app_secret or not hmac.compare_digest(x_app_secret.encode(), app_shared_secret().encode()):
        raise HTTPException(status_code=401, detail="App secret required")


# ---- browser sessions for the server-rendered admin pages -------------------------------------
# The API keeps using the X-Admin-Password header. HTML pages use a cookie instead (browsers can't send
# custom headers on navigation): a signed, expiring value derived from the admin password, never the
# password itself. HttpOnly + SameSite=Strict (also CSRF protection for the form posts).
import hashlib  # noqa: E402

from fastapi import Request  # noqa: E402

from . import timeutil  # noqa: E402

SESSION_COOKIE = "admin_session"
SESSION_TTL_SECONDS = 12 * 3600


def _sig(exp: str) -> str:
    return hmac.new(admin_password().encode(), f"admin-session:{exp}".encode(), hashlib.sha256).hexdigest()


def issue_session() -> str:
    exp = str(int(timeutil.real_now().timestamp()) + SESSION_TTL_SECONDS)
    return f"{exp}.{_sig(exp)}"


def valid_session(value: str | None) -> bool:
    exp, _, sig = (value or "").partition(".")
    if not exp.isdigit() or not sig or not hmac.compare_digest(sig.encode(), _sig(exp).encode()):
        return False
    return int(exp) > timeutil.real_now().timestamp()


def password_ok(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), admin_password().encode())


def require_admin_page(request: Request):
    """Admin HTML pages: valid cookie OR X-Admin-Password header. GET -> redirect to login; others -> 401."""
    if valid_session(request.cookies.get(SESSION_COOKIE)) or password_ok(request.headers.get("x-admin-password")):
        return
    if request.method == "GET":
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    raise HTTPException(status_code=401, detail="Admin login required")
