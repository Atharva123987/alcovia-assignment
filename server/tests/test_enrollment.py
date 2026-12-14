import threading
from datetime import timedelta

import pytest

from app.core import timeutil
from app.services import enrollment
from app.services.enrollment import EnrollmentError, enroll_student
from app.workers import queue

PARENT = {"name": "Meera Shah", "phone": "+919811112345", "email": "Meera@Example.com"}
STUDENT = {"name": "Riya Shah", "phone": "+919822223456"}


class Crash(BaseException):
    pass


def enroll(key="pay_1", source="razorpay", parent=PARENT, student=STUDENT):
    return enroll_student(source, key, parent, student)


def counts(db):
    return (db.trigger_events.count_documents({}), db.students.count_documents({}), db.jobs.count_documents({"type": "send_onboarding_link"}))


def test_first_call_creates_event_student_and_job(database):
    r = enroll()
    assert r.created is True and counts(database) == (1, 1, 1)
    s = r.student
    assert (s["student_name"], s["parent_name"], s["parent_phone"], s["parent_email"], s["student_phone"]) == \
        ("Riya Shah", "Meera Shah", "+919811112345", "meera@example.com", "+919822223456")   # email normalised
    assert s["source"] == "razorpay" and s["event_key"] == "pay_1" and s["cro_id"] in ("cro_1", "cro_2")
    job = database.jobs.find_one({"type": "send_onboarding_link"})
    assert job["dedupe_key"] == f"send_onboarding_link:{s['_id']}" and job["payload"] == {"student_id": str(s["_id"])}
    assert job["status"] == "pending" and job["run_at"] <= timeutil.now()
    assert database.trigger_events.find_one({})["student_id"] == s["_id"]


def test_same_event_key_twice_gives_one_student_one_job(database):
    a, b = enroll(), enroll()
    assert (a.created, b.created) == (True, False)
    assert a.student["_id"] == b.student["_id"] and counts(database) == (1, 1, 1)


def test_duplicate_call_with_different_payload_returns_original_and_changes_nothing(database):
    a = enroll()
    b = enroll(parent={"name": "Someone Else", "phone": "+919000000001", "email": "x@y.com"}, student={"name": "Other", "phone": ""})
    assert b.student == a.student and counts(database) == (1, 1, 1)


def test_concurrent_same_event_key_creates_one_student_and_one_job(database):
    results = []
    ts = [threading.Thread(target=lambda: results.append(enroll("pay_race"))) for _ in range(16)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert counts(database) == (1, 1, 1)
    assert len({r.student["_id"] for r in results}) == 1 and sum(r.created for r in results) == 1
    assert database.settings.find_one({"_id": "counters"})["cro_rr"] >= 1


def test_same_parent_phone_with_new_event_key_is_a_different_enrollment(database):
    a, b = enroll("pay_1"), enroll("pay_2")
    assert a.student["_id"] != b.student["_id"] and counts(database) == (2, 2, 2)
    assert a.student["parent_phone"] == b.student["parent_phone"]


def test_payment_and_trial_produce_identical_rows_apart_from_source(database):
    a = enroll("pay_9", "razorpay").student
    b = enroll("trial:abc", "trial").student
    skip = {"_id", "event_key", "source", "cro_id", "created_at"}
    assert {k: v for k, v in a.items() if k not in skip} == {k: v for k, v in b.items() if k not in skip}
    assert {a["source"], b["source"]} == {"razorpay", "trial"}
    ja, jb = (database.jobs.find_one({"dedupe_key": f"send_onboarding_link:{x['_id']}"}) for x in (a, b))
    drop = {"_id", "dedupe_key", "payload", "run_at", "created_at"}
    assert {k: v for k, v in ja.items() if k not in drop} == {k: v for k, v in jb.items() if k not in drop}
    ea, eb = (database.trigger_events.find_one({"event_key": k}) for k in ("pay_9", "trial:abc"))
    d2 = {"_id", "event_key", "source", "student_id", "cro_id", "created_at"}
    assert {k: v for k, v in ea.items() if k not in d2} == {k: v for k, v in eb.items() if k not in d2}


def test_cro_round_robin_and_duplicates_do_not_advance_it(database):
    cros = [enroll(f"p{i}").student["cro_id"] for i in range(5)]
    assert cros == ["cro_1", "cro_2", "cro_1", "cro_2", "cro_1"]
    enroll("p0"); enroll("p1")                                   # duplicates
    assert enroll("p5").student["cro_id"] == "cro_2"              # still the next in turn


def test_cro_is_stable_for_an_event_across_retries(database):
    a = enroll("p1").student["cro_id"]
    enroll("p2")
    assert enroll("p1").student["cro_id"] == a


@pytest.mark.parametrize("parent", [{"name": "M"}, {"name": "M", "phone": "", "email": ""}, {"name": "M", "phone": "  ", "email": None}])
def test_missing_phone_and_email_rejected_with_clear_error_and_nothing_written(database, parent):
    with pytest.raises(EnrollmentError) as e:
        enroll(parent=parent)
    assert "phone or email" in str(e.value) and counts(database) == (0, 0, 0)


def test_phone_only_or_email_only_is_accepted(database):
    assert enroll("a", parent={"name": "M", "phone": "+919811112345"}).student["parent_email"] is None
    assert enroll("b", parent={"name": "M", "email": "m@x.com"}).student["parent_phone"] is None


@pytest.mark.parametrize("kwargs,msg", [
    ({"source": "magic"}, "Unknown source"), ({"key": "  "}, "event_key"), ({"student": {"name": " "}}, "Student name")])
def test_other_invalid_input_rejected_without_writes(database, kwargs, msg):
    with pytest.raises(EnrollmentError) as e:
        enroll(**kwargs)
    assert msg in str(e.value) and counts(database) == (0, 0, 0)


def test_crash_after_event_insert_is_repaired_by_retry(database, monkeypatch):
    real = enrollment._create_student

    def boom(*a, **k):
        raise Crash()
    monkeypatch.setattr(enrollment, "_create_student", boom)
    with pytest.raises(Crash):
        enroll()
    assert counts(database) == (1, 0, 0)                          # event exists, no student, no job: the broken state
    monkeypatch.setattr(enrollment, "_create_student", real)
    r = enroll()                                                   # retry of the same event_key
    assert r.created is False and counts(database) == (1, 1, 1)   # repaired, nothing duplicated
    assert database.trigger_events.find_one({})["student_id"] == r.student["_id"]


def test_crash_after_student_before_job_is_repaired_by_retry(database, monkeypatch):
    real = enrollment._enqueue_link_job
    monkeypatch.setattr(enrollment, "_enqueue_link_job", lambda *a: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        enroll()
    assert counts(database) == (1, 1, 0)
    monkeypatch.setattr(enrollment, "_enqueue_link_job", real)
    enroll()
    assert counts(database) == (1, 1, 1)


def test_crash_between_event_insert_and_cro_assignment_is_repaired_without_double_counting(database, monkeypatch):
    monkeypatch.setattr(enrollment, "_assign_cro", lambda: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        enroll()
    assert database.trigger_events.find_one({})["cro_id"] is None
    monkeypatch.undo()
    r = enroll()
    assert r.student["cro_id"] == "cro_1" and counts(database) == (1, 1, 1)


def test_repair_after_crash_uses_original_payload(database, monkeypatch):
    monkeypatch.setattr(enrollment, "_create_student", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        enroll()
    monkeypatch.undo()
    r = enroll(parent={"name": "Different", "phone": "+919000000009", "email": ""})   # retry arrives with other data
    assert r.student["parent_name"] == "Meera Shah"


def test_created_at_uses_fast_forward_clock_and_job_is_due_now(database):
    timeutil.advance(hours=3)
    r = enroll()
    assert timedelta(hours=3) - timedelta(seconds=3) < r.student["created_at"] - timeutil.real_now() < timedelta(hours=3, seconds=3)
    assert database.jobs.find_one({"type": "send_onboarding_link"})["run_at"] <= timeutil.now()


def test_job_without_handler_fails_visibly_for_now(database):
    from app.workers import worker
    enroll()
    queue_job = database.jobs.find_one({"type": "send_onboarding_link"})
    assert queue_job["status"] == "pending"
    worker.tick()
    j = database.jobs.find_one({"type": "send_onboarding_link"})
    assert j["status"] == "pending" and "no handler" in j["last_error"]   # expected until task 10 adds the handler
