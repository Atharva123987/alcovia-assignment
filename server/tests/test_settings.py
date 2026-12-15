import pytest
from fastapi.testclient import TestClient

from app import db
from app.core import timeutil
from app.db.seed import seed
from app.main import app
from app.services import settings as S

H = {"X-Admin-Password": "pw"}


@pytest.fixture()
def client(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with TestClient(app) as c:
        yield c


def raw():
    return db.get_db().settings.find_one({"_id": "config"})


def put(client, body, method="PUT"):
    return client.request(method, "/admin/settings", json=body, headers=H)


def test_defaults_exist_after_first_boot(client):
    r = client.get("/admin/settings", headers=H)
    assert r.status_code == 200 and r.json() == S.DEFAULTS
    assert r.json()["reminder_interval_hours"] == 4 and r.json()["max_reminders"] == 6 and r.json()["quiet_start"] == "20:00" and r.json()["quiet_end"] == "08:00"
    assert "clock_offset_ms" not in r.json() and raw()["clock_offset_ms"] == 0


def test_update_is_visible_to_next_get_settings_call_without_cache(client):
    r = put(client, {"reminder_interval_hours": 1})
    assert r.status_code == 200 and r.json()["reminder_interval_hours"] == 1
    assert S.get_settings()["reminder_interval_hours"] == 1
    db.get_db().settings.update_one({"_id": "config"}, {"$set": {"reminder_interval_hours": 2}})  # out-of-band edit is seen too
    assert S.get_settings()["reminder_interval_hours"] == 2
    assert client.get("/admin/settings", headers=H).json()["reminder_interval_hours"] == 2


def test_post_works_like_put_and_partial_update_keeps_other_keys(client):
    r = put(client, {"max_reminders": 8, "quiet_start": "21:30"}, "POST")
    assert r.status_code == 200
    s = r.json()
    assert s["max_reminders"] == 8 and s["quiet_start"] == "21:30" and s["quiet_end"] == "08:00" and s["reminder_interval_hours"] == 4


def test_survives_restart(test_uri, monkeypatch):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with TestClient(app) as c:
        put(c, {"link_ttl_hours": 12, "apk_url": "https://x.test/a.apk"})
    with TestClient(app) as c:  # a fresh boot re-runs the seed
        s = c.get("/admin/settings", headers=H).json()
    assert s["link_ttl_hours"] == 12 and s["apk_url"] == "https://x.test/a.apk"


@pytest.mark.parametrize(
    "body",
    [
        {"reminder_interval_hours": 0},
        {"reminder_interval_hours": -1},
        {"reminder_interval_hours": "abc"},
        {"reminder_interval_hours": "4"},
        {"reminder_interval_hours": True},
        {"reminder_interval_hours": None},
        {"reminder_interval_hours": 10**9},
        {"reminder_interval_hours": 169},
        {"reminder_interval_hours": [4]},
        {"max_reminders": 0},
        {"max_reminders": -3},
        {"max_reminders": 2.5},
        {"max_reminders": True},
        {"max_reminders": 10**30},
        {"max_reminders": "six"},
        {"quiet_start": "25:00"},
        {"quiet_start": "8pm"},
        {"quiet_start": "8:00"},
        {"quiet_end": "08:60"},
        {"quiet_end": ""},
        {"quiet_end": 8},
        {"quiet_end": None},
        {"quiet_start": "20:00", "quiet_end": "20:00"},
        {"quiet_start": "08:00"},  # second: equals existing quiet_end
        {"inactivity_days": 0},
        {"inactivity_days": 1.5},
        {"inactivity_days": False},
        {"inactivity_days": 366},
        {"stuck_threshold_hours": 0},
        {"stuck_threshold_hours": -5},
        {"stuck_threshold_hours": 10**6},
        {"link_ttl_hours": 0},
        {"link_ttl_hours": 721},
        {"escalation_after": 3},
        {"escalation_after": 6, "max_reminders": 6},
        {"quiet_start_hour": 20},  # removed keys
        {"apk_url": "ftp://x"},
        {"apk_url": "not a url"},
        {"apk_url": 5},
        {"apk_url": "javascript:alert(1)"},
        {"nope": 1},
        {"clock_offset_ms": 5},
        {"_id": "x"},
        {},
    ],
)
def test_invalid_values_422_and_nothing_changes(client, body):
    before = raw()
    r = put(client, body)
    assert r.status_code == 422 and r.json()["detail"] and all(isinstance(m, str) for m in r.json()["detail"])
    assert raw() == before and client.get("/admin/settings", headers=H).json() == S.get_settings()


def test_partial_with_one_valid_one_invalid_writes_nothing(client):
    before = raw()
    r = put(client, {"reminder_interval_hours": 1, "max_reminders": 0})
    assert r.status_code == 422 and raw() == before and S.get_settings()["reminder_interval_hours"] == 4
    r = put(client, {"reminder_interval_hours": 1, "mystery": 1})
    assert r.status_code == 422 and raw() == before
    assert "max_reminders" in " ".join(put(client, {"max_reminders": 0}).json()["detail"])


def test_nan_and_infinity_in_raw_json_body_rejected(client):
    for tok in ("NaN", "Infinity", "-Infinity"):
        r = client.put("/admin/settings", content=f'{{"reminder_interval_hours": {tok}}}', headers={**H, "content-type": "application/json"})
        assert r.status_code == 422, tok
    assert S.get_settings()["reminder_interval_hours"] == 4


def test_non_object_bodies_rejected(client):
    for body in ([1, 2], "x", 5, None):
        assert put(client, body).status_code == 422


def test_escalation_after_is_gone_and_rejected_with_a_clear_message(client):
    assert "escalation_after" not in client.get("/admin/settings", headers=H).json()
    r = put(client, {"escalation_after": 3})
    assert r.status_code == 422 and "max_reminders" in r.json()["detail"][0] and "escalation_after" in r.json()["detail"][0]


def test_max_reminders_can_be_changed_freely(client):
    assert put(client, {"max_reminders": 3}).status_code == 200 and S.get_settings()["max_reminders"] == 3
    assert put(client, {"max_reminders": 10}).status_code == 200


def test_old_doc_with_escalation_after_is_ignored_on_read_and_dropped_by_seed(database):
    seed(database)
    database.settings.update_one({"_id": "config"}, {"$set": {"escalation_after": 4, "quiet_start_hour": 21, "max_reminders": 5}})
    assert "escalation_after" not in S.get_settings() and S.get_settings()["max_reminders"] == 5  # harmless before the seed runs
    seed(database)
    d = database.settings.find_one({"_id": "config"})
    assert "escalation_after" not in d and "quiet_start_hour" not in d and d["max_reminders"] == 5


def test_clock_offset_is_untouched_by_settings_updates(client):
    timeutil.advance(hours=3)
    off = timeutil.get_offset_ms()
    assert put(client, {"clock_offset_ms": 0}).status_code == 422
    put(client, {"reminder_interval_hours": 2})
    assert timeutil.get_offset_ms() == off == raw()["clock_offset_ms"] != 0


def test_float_hours_ok_and_boundaries(client):
    assert put(client, {"reminder_interval_hours": 0.5, "stuck_threshold_hours": 720, "link_ttl_hours": 720, "inactivity_days": 365}).status_code == 200
    assert put(client, {"quiet_start": "00:00", "quiet_end": "23:59"}).status_code == 200


def test_requires_admin_auth(client):
    for method in ("GET", "PUT", "POST"):
        assert client.request(method, "/admin/settings", json={"max_reminders": 5} if method != "GET" else None).status_code in (401, 403)
        assert client.request(method, "/admin/settings", headers={"X-Admin-Password": "wrong"}, json={"max_reminders": 5} if method != "GET" else None).status_code in (401, 403)
    assert raw()["max_reminders"] == 6


def test_link_ttl_setting_drives_new_links(client):
    from app.services.enrollment import enroll_student
    from app.services.links import issue_link

    put(client, {"link_ttl_hours": 5})
    sid = enroll_student("trial", "trial:s1", {"name": "M", "phone": "+919811112345", "email": ""}, {"name": "R", "phone": ""}).student["_id"]
    l = db.get_db().onboarding_links
    issue_link(sid)
    d = l.find_one({})
    assert (d["expires_at"] - d["created_at"]).total_seconds() == 5 * 3600


# ---------- seeding ----------
def test_seed_adds_missing_keys_without_overwriting_edits(database):
    seed(database)
    database.settings.update_one({"_id": "config"}, {"$set": {"reminder_interval_hours": 9, "quiet_start": "22:15"}, "$unset": {"inactivity_days": "", "apk_url": ""}})
    seed(database)
    d = database.settings.find_one({"_id": "config"})
    assert d["reminder_interval_hours"] == 9 and d["quiet_start"] == "22:15"  # edits kept
    assert d["inactivity_days"] == S.DEFAULTS["inactivity_days"] and d["apk_url"] == S.DEFAULTS["apk_url"]  # missing keys merged
    assert database.settings.count_documents({"_id": "config"}) == 1


def test_seed_merges_a_new_default_key_into_a_legacy_doc(database):
    database.settings.delete_many({})
    database.settings.insert_one({"_id": "config", "reminder_interval_hours": 7, "clock_offset_ms": 12345})  # old-shape doc
    seed(database)
    d = database.settings.find_one({"_id": "config"})
    assert d["reminder_interval_hours"] == 7 and d["clock_offset_ms"] == 12345 and d["quiet_start"] == "20:00" and d["max_reminders"] == 6


def test_get_settings_falls_back_to_defaults_for_missing_or_corrupt_values(database):
    database.settings.delete_many({})
    assert S.get_settings() == S.DEFAULTS  # no doc at all
    database.settings.insert_one({"_id": "config", "max_reminders": "lots", "quiet_start": "99:99", "reminder_interval_hours": 3})
    s = S.get_settings()
    assert s["max_reminders"] == 6 and s["quiet_start"] == "20:00" and s["reminder_interval_hours"] == 3
