from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from .config import mongodb_uri
from .timeutil import now_utc

COLLECTIONS = [
    "students", "cros", "trigger_events", "onboarding_links", "jobs", "notifications",
    "settings", "templates", "question_nodes", "answers", "app_events", "engagement_events",
]

# (collection, keys, options). Unique indexes double as the idempotency backstop for later tasks.
INDEXES = [
    ("students", [("parent_phone", ASCENDING)], {}),
    ("students", [("parent_email", ASCENDING)], {}),
    ("students", [("student_phone", ASCENDING)], {}),
    ("students", [("cro_id", ASCENDING)], {}),
    ("students", [("source", ASCENDING)], {}),
    ("students", [("created_at", DESCENDING)], {}),
    ("cros", [("code", ASCENDING)], {"unique": True}),
    ("trigger_events", [("event_key", ASCENDING)], {"unique": True}),
    ("onboarding_links", [("token_hash", ASCENDING)], {"unique": True}),
    ("onboarding_links", [("student_id", ASCENDING)], {}),
    ("jobs", [("key", ASCENDING)], {"unique": True}),
    ("jobs", [("status", ASCENDING), ("run_at", ASCENDING)], {}),
    ("notifications", [("idempotency_key", ASCENDING)], {"unique": True}),
    ("notifications", [("student_id", ASCENDING), ("created_at", DESCENDING)], {}),
    ("templates", [("key", ASCENDING)], {"unique": True}),
    ("question_nodes", [("key", ASCENDING)], {"unique": True}),
    ("answers", [("student_id", ASCENDING), ("question_key", ASCENDING)], {"unique": True}),
    ("app_events", [("student_id", ASCENDING), ("at", DESCENDING)], {}),
    ("engagement_events", [("student_id", ASCENDING), ("at", DESCENDING)], {}),
]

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

_client: MongoClient | None = None
_db: Database | None = None


class DatabaseUnavailable(RuntimeError):
    pass


def connect(uri: str | None = None, timeout_ms: int = 3000) -> Database:
    """Connect and verify reachability; raise a clear error (no credentials in the message) if not."""
    global _client, _db
    uri = uri or mongodb_uri()
    client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms, tz_aware=True)
    try:
        client.admin.command("ping")
    except PyMongoError as e:
        client.close()
        raise DatabaseUnavailable(
            f"Cannot reach MongoDB ({type(e).__name__}). Start it (e.g. `docker start alcovia-mongo`) "
            "or set MONGODB_URI in server/.env."
        ) from e
    _client, _db = client, client.get_default_database(default="alcovia")
    return _db


def get_db() -> Database:
    if _db is None:
        raise DatabaseUnavailable("Database not initialised")
    return _db


def close() -> None:
    global _client, _db
    if _client:
        _client.close()
    _client = _db = None


def ensure_indexes(db: Database) -> None:
    for coll, keys, opts in INDEXES:
        db[coll].create_index(keys, **opts)  # idempotent


def seed(db: Database) -> None:
    """Upserts with $setOnInsert: running it any number of times never duplicates or overwrites edits."""
    for cro in SEED_CROS:
        db.cros.update_one({"code": cro["code"]}, {"$setOnInsert": {**cro, "created_at": now_utc()}}, upsert=True)
    db.settings.update_one({"_id": "config"}, {"$setOnInsert": DEFAULT_SETTINGS}, upsert=True)


def init_db(uri: str | None = None) -> Database:
    db = connect(uri)
    ensure_indexes(db)
    seed(db)
    return db
