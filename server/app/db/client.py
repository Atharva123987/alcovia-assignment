"""MongoDB connection management."""
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from ..core.config import mongodb_uri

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
