"""Configuration from environment variables (and a gitignored .env). Never logs secrets."""

import os
from pathlib import Path

from dotenv import load_dotenv

_here = Path(__file__).resolve().parents[2]  # server/
for _p in (_here / ".env", _here.parent / ".env"):  # server/.env, then repo-root .env; real env vars win
    load_dotenv(_p, override=False)

DEFAULT_MONGODB_URI = "mongodb://localhost:27017/alcovia"


def mongodb_uri() -> str:
    return os.environ.get("MONGODB_URI") or DEFAULT_MONGODB_URI


def admin_password() -> str:
    return os.environ.get("ADMIN_PASSWORD") or "admin"  # documented dev default; set a real one in .env


def openrouter_key() -> str:
    return os.environ.get("OPENROUTER_API_KEY", "")  # never print/log this


def worker_enabled() -> bool:
    return os.environ.get("WORKER_ENABLED", "1") not in ("0", "false", "False")


def worker_interval_seconds() -> float:
    return float(os.environ.get("WORKER_INTERVAL_SECONDS", "3"))


def webhook_secret() -> str:
    """HMAC secret shared with the (mock) payment provider. Dev default only; set a real one in .env."""
    return os.environ.get("RAZORPAY_WEBHOOK_SECRET") or "dev_webhook_secret"


def base_url() -> str:
    """Public origin used to build links sent to parents."""
    return (os.environ.get("BASE_URL") or "http://localhost:8000").rstrip("/")


def app_shared_secret() -> str:
    """Shared secret the Expo app sends in X-App-Secret. Dev default only; set a real one in .env."""
    return os.environ.get("APP_SHARED_SECRET") or "dev_app_secret"


def openrouter_model() -> str:
    return os.environ.get("OPENROUTER_MODEL") or "openai/gpt-4o-mini"


def cors_origins() -> list[str]:
    """Browser origins allowed to call the API (e.g. the Expo web dev server). Empty = CORS off. Never '*'."""
    return [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip() and o.strip() != "*"]
