"""Secure, expiring, per-student onboarding links.

- token = secrets.token_urlsafe(32) (256 bits). ONLY sha256(token) is stored; the plaintext exists only in the
  message that carries the link.
- issue_link() creates a new token and invalidates every older one for that student. Races are safe: only the
  token with the greatest ObjectId survives, so concurrent resends can never leave a student with zero valid links.
- resolve_link() maps a token to exactly one student, or to a single generic "invalid" outcome that does not
  reveal whether the token was unknown, expired or replaced.
"""
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from bson import ObjectId

from ..core import timeutil
from ..core.config import base_url
from ..db import get_db

DEFAULT_TTL_HOURS = 72
_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")  # real tokens are 43 chars; anything else can't be one


def ttl_hours() -> int:
    return (get_db().settings.find_one({"_id": "config"}) or {}).get("link_ttl_hours", DEFAULT_TTL_HOURS)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class IssuedLink:
    token: str          # plaintext: handle with care, never store or log
    url: str
    expires_at: datetime


def issue_link(student_id: ObjectId) -> IssuedLink:
    db = get_db()
    if db.students.count_documents({"_id": student_id}, limit=1) == 0:
        raise LookupError(f"Student {student_id} not found")
    ttl = ttl_hours()
    t = timeutil.now().replace(microsecond=timeutil.now().microsecond // 1000 * 1000)  # Mongo keeps ms
    token, link_id = secrets.token_urlsafe(32), ObjectId()
    expires_at = t + timedelta(hours=ttl)
    db.onboarding_links.insert_one({"_id": link_id, "student_id": student_id, "token_hash": hash_token(token),
                                    "created_at": t, "expires_at": expires_at, "used_at": None, "invalidated_at": None})
    db.onboarding_links.update_many({"student_id": student_id, "_id": {"$lt": link_id}, "invalidated_at": None},
                                    {"$set": {"invalidated_at": t}})
    return IssuedLink(token, f"{base_url()}/onboard/{token}", expires_at)


@dataclass
class LinkResult:
    status: str                 # "valid" | "used" | "invalid"
    student: dict | None = None
    link: dict | None = None


INVALID = LinkResult("invalid")


def resolve_link(token: str | None) -> LinkResult:
    if not token or not _TOKEN_SHAPE.fullmatch(token):
        return INVALID
    h = hash_token(token)
    db = get_db()
    link = db.onboarding_links.find_one({"token_hash": h})
    if link is None or not hmac.compare_digest(link["token_hash"].encode(), h.encode()):
        return INVALID
    if link.get("invalidated_at") is not None:
        return INVALID
    student = db.students.find_one({"_id": link["student_id"]})
    if student is None:
        return INVALID
    if link.get("used_at") is not None:
        return LinkResult("used", student, link)         # form already submitted: thank-you, not the form
    if link["expires_at"] <= timeutil.now():
        return INVALID
    return LinkResult("valid", student, link)


def mark_used(link_id: ObjectId) -> None:
    """Called when the parent submits the form (task 15). Idempotent: the first timestamp wins."""
    get_db().onboarding_links.update_one({"_id": link_id, "used_at": None}, {"$set": {"used_at": timeutil.now()}})
