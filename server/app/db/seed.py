"""Idempotent seed data."""

from pymongo.database import Database

from ..core.timeutil import now
from ..services.question_tree import seed_questions
from ..services.settings import DEFAULTS, OBSOLETE
from ..services.templates import DEFAULT_TEMPLATES

DEFAULT_SETTINGS = {**DEFAULTS, "clock_offset_ms": 0}  # clock_offset_ms: fast-forward offset, owned by the clock API
SEED_CROS = [
    {"code": "cro_1", "name": "Asha Verma", "phone": "+919800000001", "email": "asha@alcovia.example"},
    {"code": "cro_2", "name": "Rohan Mehta", "phone": "+919800000002", "email": "rohan@alcovia.example"},
]


def seed(db: Database) -> None:
    """Upserts with $setOnInsert: running it any number of times never duplicates or overwrites edits."""
    for cro in SEED_CROS:
        db.cros.update_one({"code": cro["code"]}, {"$setOnInsert": {**cro, "created_at": now()}}, upsert=True)
    for key, body in DEFAULT_TEMPLATES.items():  # admin edits survive restarts ($setOnInsert)
        db.templates.update_one({"key": key}, {"$setOnInsert": {"key": key, "body": body}}, upsert=True)
    db.settings.update_one({"_id": "config"}, {"$setOnInsert": DEFAULT_SETTINGS}, upsert=True)
    for key, value in DEFAULT_SETTINGS.items():  # a key added to the defaults later joins an existing doc; edits are never touched
        db.settings.update_one({"_id": "config", key: {"$exists": False}}, {"$set": {key: value}})
    db.settings.update_one({"_id": "config"}, {"$unset": {k: "" for k in OBSOLETE}})  # drop keys that no longer exist
    seed_questions(db)
