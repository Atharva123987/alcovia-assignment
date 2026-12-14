"""Idempotent seed data."""
from pymongo.database import Database

from ..core.timeutil import now
from ..services.templates import DEFAULT_TEMPLATES

DEFAULT_SETTINGS = {
    "reminder_interval_hours": 4,
    "max_reminders": 6,
    "quiet_start_hour": 20,   # IST; no reminders from 20:00 ...
    "quiet_end_hour": 8,      # ... until 08:00 IST
    "link_ttl_hours": 72,
    "clock_offset_ms": 0,     # fast-forward offset for demos
}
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
