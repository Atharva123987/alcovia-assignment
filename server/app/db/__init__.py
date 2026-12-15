"""Database package. `init_db()` = connect + ensure indexes + seed (all idempotent)."""

from .client import DatabaseUnavailable, close, connect, get_db
from .indexes import COLLECTIONS, INDEXES, ensure_indexes
from .seed import DEFAULT_SETTINGS, SEED_CROS, seed


def init_db(uri: str | None = None):
    db = connect(uri)
    ensure_indexes(db)
    seed(db)
    return db
