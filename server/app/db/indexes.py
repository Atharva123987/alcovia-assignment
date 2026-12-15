"""Collections and indexes. Unique indexes double as the idempotency backstop."""

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database

COLLECTIONS = [
    "students",
    "cros",
    "trigger_events",
    "onboarding_links",
    "jobs",
    "notifications",
    "settings",
    "templates",
    "question_nodes",
    "answers",
    "llm_phrasings",
    "app_events",
    "engagement_events",
    "admin_actions",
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
    ("jobs", [("dedupe_key", ASCENDING)], {"unique": True}),
    ("jobs", [("status", ASCENDING), ("run_at", ASCENDING)], {}),
    ("notifications", [("idempotency_key", ASCENDING)], {"unique": True}),
    ("notifications", [("student_id", ASCENDING), ("created_at", DESCENDING)], {}),
    ("templates", [("key", ASCENDING)], {"unique": True}),
    ("question_nodes", [("key", ASCENDING)], {"unique": True}),
    ("answers", [("student_id", ASCENDING), ("question_key", ASCENDING)], {"unique": True}),
    ("llm_phrasings", [("student_id", ASCENDING), ("question_key", ASCENDING), ("ctx", ASCENDING), ("text_hash", ASCENDING)], {"unique": True}),
    ("app_events", [("student_id", ASCENDING), ("at", DESCENDING)], {}),
    # one first_login / installed row per student, however often the app calls
    ("app_events", [("student_id", ASCENDING), ("type", ASCENDING)], {"unique": True, "partialFilterExpression": {"type": {"$in": ["first_login", "installed"]}}}),
    ("engagement_events", [("student_id", ASCENDING), ("at", DESCENDING)], {}),
    # one study log per student per IST day (the server picks the date)
    ("engagement_events", [("student_id", ASCENDING), ("type", ASCENDING), ("date", ASCENDING)], {"unique": True, "partialFilterExpression": {"type": "study_log"}}),
    ("admin_actions", [("student_id", ASCENDING), ("at", DESCENDING)], {}),
    # one admin action per rendered resend button (double-click / double-submit protection)
    ("admin_actions", [("click_token", ASCENDING)], {"unique": True, "partialFilterExpression": {"click_token": {"$type": "string"}}}),
]


# Indexes from earlier schema versions that must not linger (a stale unique index breaks inserts).
OBSOLETE_INDEXES = [("jobs", "key_1")]


def ensure_indexes(db: Database) -> None:
    existing = {c: {i["name"] for i in db[c].list_indexes()} for c, _ in OBSOLETE_INDEXES if c in db.list_collection_names()}
    for coll, name in OBSOLETE_INDEXES:
        if name in existing.get(coll, set()):
            db[coll].drop_index(name)
    for coll, keys, opts in INDEXES:
        db[coll].create_index(keys, **opts)  # idempotent
