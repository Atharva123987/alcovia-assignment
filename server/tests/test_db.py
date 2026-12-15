import pytest
from pymongo.errors import DuplicateKeyError

from app import db as appdb


def test_all_collections_get_expected_indexes(database):
    for coll, keys, _ in appdb.INDEXES:
        existing = [list(i["key"].items()) for i in database[coll].list_indexes()]
        assert [(k, d) for k, d in keys] in existing, (coll, keys)


@pytest.mark.parametrize(
    "coll,doc",
    [
        ("trigger_events", {"event_key": "pay_1"}),
        ("jobs", {"dedupe_key": "send_link:1"}),
        ("notifications", {"idempotency_key": "k1"}),
        ("onboarding_links", {"token_hash": "h1"}),
        ("templates", {"key": "custom_x"}),
        ("question_nodes", {"key": "q1"}),
        ("answers", {"student_id": "s1", "question_key": "q1"}),
        ("cros", {"code": "cro_1"}),  # seeded already -> duplicate
    ],
)
def test_duplicate_insert_into_unique_index_is_rejected(database, coll, doc):
    if coll != "cros":
        database[coll].insert_one(dict(doc))
    with pytest.raises(DuplicateKeyError):
        database[coll].insert_one(dict(doc))


@pytest.mark.parametrize(
    "coll,doc",
    [
        ("trigger_events", {"event_key": "pay_1"}),
        ("jobs", {"dedupe_key": "send_link:1"}),
        ("notifications", {"idempotency_key": "k1"}),
        ("onboarding_links", {"token_hash": "h1"}),
        ("templates", {"key": "custom_x"}),
        ("question_nodes", {"key": "q1"}),
        ("answers", {"student_id": "s1", "question_key": "q1"}),
        ("cros", {"code": "cro_1"}),  # seeded already -> duplicate
    ],
)
def test_duplicate_insert_into_unique_index_is_rejected_more(database, coll, doc):
    if coll != "cros":
        database[coll].insert_one(dict(doc))
    with pytest.raises(DuplicateKeyError):
        database[coll].insert_one(dict(doc))


def test_seed_creates_cros_and_settings(database):
    assert database.cros.count_documents({}) == 2
    cfg = database.settings.find_one({"_id": "config"})
    assert cfg["max_reminders"] == 6 and cfg["reminder_interval_hours"] == 4
    assert (cfg["quiet_start"], cfg["quiet_end"]) == ("20:00", "08:00")


def test_restart_does_not_duplicate_seed_and_keeps_data_and_edits(test_uri):
    d = appdb.init_db(test_uri)
    d.students.insert_one({"name": "keep me"})
    d.settings.update_one({"_id": "config"}, {"$set": {"max_reminders": 9}})  # admin edit
    d.cros.update_one({"code": "cro_1"}, {"$set": {"name": "Edited"}})
    appdb.close()
    for _ in range(2):  # restart twice
        d = appdb.init_db(test_uri)
        appdb.close()
    d = appdb.init_db(test_uri)
    assert d.cros.count_documents({}) == 2
    assert d.settings.count_documents({}) == 1
    assert d.settings.find_one({"_id": "config"})["max_reminders"] == 9  # not overwritten by re-seed
    assert d.cros.find_one({"code": "cro_1"})["name"] == "Edited"
    assert d.students.count_documents({}) == 1
    appdb.close()


def test_concurrent_style_double_seed_is_safe(database):
    appdb.seed(database)
    appdb.seed(database)
    assert database.cros.count_documents({}) == 2


def test_unreachable_mongo_gives_clear_error():
    with pytest.raises(appdb.DatabaseUnavailable) as e:
        appdb.connect("mongodb://localhost:1/alcovia", timeout_ms=300)
    assert "Cannot reach MongoDB" in str(e.value) and "MONGODB_URI" in str(e.value)


def test_obsolete_task01_jobs_key_index_is_dropped_on_startup(test_uri):
    d = appdb.init_db(test_uri)
    d.jobs.create_index("key", unique=True)  # what a task-01-era database still has
    appdb.close()
    d = appdb.init_db(test_uri)
    assert "key_1" not in {i["name"] for i in d.jobs.list_indexes()}
    d.jobs.insert_one({"dedupe_key": "a"})
    d.jobs.insert_one({"dedupe_key": "b"})  # would collide on key:null before
    appdb.close()
