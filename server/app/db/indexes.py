"""Collections and indexes. Unique indexes double as the idempotency backstop."""
from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database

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


def ensure_indexes(db: Database) -> None:
    for coll, keys, opts in INDEXES:
        db[coll].create_index(keys, **opts)  # idempotent
