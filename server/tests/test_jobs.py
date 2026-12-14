import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import db as appdb
from app.core import timeutil
from app.main import app
from app.workers import queue, worker
from app.workers.registry import HANDLERS, register


@pytest.fixture(autouse=True)
def clean_handlers():
    saved = dict(HANDLERS)
    yield
    HANDLERS.clear(); HANDLERS.update(saved)


@pytest.fixture()
def calls():
    log = []

    @register("t")
    def _h(job):
        log.append(job["dedupe_key"])
    return log


def job(database, key):
    return database.jobs.find_one({"dedupe_key": key})


def test_due_job_runs_exactly_once(database, calls):
    queue.enqueue("t", "a", run_at=timeutil.now() - timedelta(minutes=5))
    assert worker.tick() == 1
    assert worker.tick() == 0 and worker.tick() == 0
    assert calls == ["a"]
    j = job(database, "a")
    assert j["status"] == "done" and j["attempts"] == 1 and "lease_until" not in j


def test_enqueue_defaults_to_run_now(database, calls):
    queue.enqueue("t", "now")
    assert worker.tick() == 1 and calls == ["now"]


def test_future_job_waits_until_clock_advanced(database, calls):
    queue.enqueue("t", "later", run_at=timeutil.now() + timedelta(hours=4))
    assert worker.tick() == 0 and calls == []
    timeutil.advance(hours=3)
    assert worker.tick() == 0
    timeutil.advance(hours=1, minutes=1)
    assert worker.tick() == 1 and calls == ["later"]
    assert worker.tick() == 0 and calls == ["later"]


def test_jobs_run_in_run_at_order(database):
    order = []
    register("o")(lambda j: order.append(j["dedupe_key"]))
    base = timeutil.now() - timedelta(hours=1)
    queue.enqueue("o", "third", run_at=base + timedelta(minutes=3))
    queue.enqueue("o", "first", run_at=base)
    queue.enqueue("o", "second", run_at=base + timedelta(minutes=2))
    worker.tick()
    assert order == ["first", "second", "third"]


def test_duplicate_enqueue_yields_one_row(database, calls):
    assert queue.enqueue("t", "dup", payload={"v": 1}) is True
    assert queue.enqueue("t", "dup", payload={"v": 2}) is False
    assert database.jobs.count_documents({"dedupe_key": "dup"}) == 1
    assert job(database, "dup")["payload"] == {"v": 1}  # original untouched
    worker.tick()
    assert queue.enqueue("t", "dup") is False  # even after it is done
    worker.tick()
    assert calls == ["dup"]


def test_concurrent_duplicate_enqueue_yields_one_row(database):
    results = []
    ts = [threading.Thread(target=lambda: results.append(queue.enqueue("t", "race"))) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert database.jobs.count_documents({"dedupe_key": "race"}) == 1
    assert results.count(True) == 1


def test_two_workers_never_run_the_same_job_twice(database):
    runs = []
    lock = threading.Lock()

    def h(j):
        with lock:
            runs.append(j["dedupe_key"])
    register("c")(h)
    for i in range(30):
        queue.enqueue("c", f"k{i}")
    ts = [threading.Thread(target=worker.tick, args=(f"w{n}",)) for n in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(runs) == sorted(f"k{i}" for i in range(30))  # each exactly once
    assert database.jobs.count_documents({"status": "done"}) == 30


def test_claim_is_atomic_for_a_single_job(database):
    queue.enqueue("t", "solo")
    got = []
    ts = [threading.Thread(target=lambda n=n: got.append(queue.claim_one(f"w{n}"))) for n in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len([g for g in got if g]) == 1


def test_crashed_job_with_expired_lease_is_picked_up_after_restart_and_completes_once(test_uri, calls):
    database = appdb.init_db(test_uri)
    queue.enqueue("t", "crashy")
    claimed = queue.claim_one("dead-worker")           # worker takes it ... and is killed mid-job
    assert claimed["status"] == "running"
    appdb.close()
    database = appdb.init_db(test_uri)                  # restart: data persists
    assert worker.tick() == 0                           # lease still valid -> NOT stolen while alive
    database.jobs.update_one({"dedupe_key": "crashy"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    assert worker.tick() == 1                           # expired lease -> back to pending -> runs
    assert worker.tick() == 0
    assert calls == ["crashy"]
    j = job(database, "crashy")
    assert j["status"] == "done" and j["attempts"] == 2  # the crashed attempt is counted
    appdb.close()


def test_stale_worker_cannot_overwrite_new_owner(database, calls):
    queue.enqueue("t", "stale")
    old = queue.claim_one("old")
    database.jobs.update_one({"dedupe_key": "stale"}, {"$set": {"lease_until": timeutil.real_now() - timedelta(seconds=1)}})
    queue.recover_expired_leases()
    new = queue.claim_one("new")
    queue.mark_done(old)                                # old worker wakes up late
    assert job(database, "stale")["status"] == "running"
    queue.mark_done(new)
    assert job(database, "stale")["status"] == "done"


def test_failure_retries_with_backoff_then_fails_visibly(database):
    attempts = []

    @register("bad")
    def _bad(j):
        attempts.append(1)
        raise RuntimeError("boom")

    queue.enqueue("bad", "f", max_attempts=3)
    assert worker.tick() == 1
    j = job(database, "f")
    assert j["status"] == "pending" and j["attempts"] == 1 and "boom" in j["last_error"]
    assert abs((j["run_at"] - timeutil.now()).total_seconds() - 30) < 3        # 30s backoff
    assert worker.tick() == 0                                                  # not before backoff elapsed
    timeutil.advance(minutes=1)
    assert worker.tick() == 1
    j = job(database, "f")
    assert j["status"] == "pending" and abs((j["run_at"] - timeutil.now()).total_seconds() - 60) < 3  # doubled
    timeutil.advance(minutes=2)
    assert worker.tick() == 1
    j = job(database, "f")
    assert j["status"] == "failed" and j["attempts"] == 3 and "RuntimeError: boom" in j["last_error"]
    assert "lease_until" not in j and j["finished_at"] is not None
    timeutil.advance(hours=10)
    assert worker.tick() == 0 and len(attempts) == 3                          # failed stays failed, visible, not retried


def test_one_failing_job_does_not_block_others(database, calls):
    register("bad")(lambda j: 1 / 0)
    queue.enqueue("bad", "x"); queue.enqueue("t", "y")
    assert worker.tick() == 2 and calls == ["y"]


def test_unknown_job_type_fails_visibly(database):
    queue.enqueue("nobody-handles-this", "u", max_attempts=1)
    worker.tick()
    j = job(database, "u")
    assert j["status"] == "failed" and "no handler" in j["last_error"]


def test_handler_can_succeed_after_transient_failure(database):
    state = {"n": 0}

    @register("flaky")
    def _f(j):
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("net")

    queue.enqueue("flaky", "fl")
    worker.tick(); timeutil.advance(minutes=1); worker.tick()
    assert job(database, "fl")["status"] == "done" and state["n"] == 2


def test_fast_forward_runs_chain_in_order(database):
    seen = []
    register("chain")(lambda j: seen.append(j["dedupe_key"]))
    for h in (4, 8, 12):
        queue.enqueue("chain", f"r{h}", run_at=timeutil.now() + timedelta(hours=h))
    timeutil.advance(hours=9)
    worker.tick()
    assert seen == ["r4", "r8"]


def test_lifespan_starts_background_worker_and_stops_cleanly(monkeypatch, test_uri):
    monkeypatch.setenv("MONGODB_URI", test_uri)
    monkeypatch.setenv("WORKER_ENABLED", "1")
    monkeypatch.setenv("WORKER_INTERVAL_SECONDS", "0.05")
    done = threading.Event()
    register("bg")(lambda j: done.set())
    with TestClient(app):
        queue.enqueue("bg", "bg1")
        assert done.wait(5), "background worker did not pick up the job"
    # after shutdown the loop is cancelled: a new job is not processed
    appdb.init_db(test_uri)
    done.clear(); queue.enqueue("bg", "bg2"); time.sleep(0.3)
    assert not done.is_set()
    appdb.close()
