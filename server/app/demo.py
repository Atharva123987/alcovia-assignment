"""Demo seeder for the Loom:  python -m app.demo   (from server/)

Builds a populated admin panel in a DEDICATED demo database (default `alcovia_demo`, or env DEMO_DB) using the REAL services:
payment/trial enrolment, the job queue + worker (ticked in-process), the parent form, first login, the question engine, study
logs, pause. Nothing derived (stage, attention, history) is written by hand; the app clock is fast-forwarded step by step so the
history is realistic.

Safety: it DROPS and recreates only the demo database, so it is re-runnable. It refuses any database whose name does not contain
"demo" or "test", and the database named in MONGODB_URI (your dev DB, `alcovia` by default) is never touched, whatever the flags.
The fast-forward clock offset lives in that demo DB (so the dev DB's clock is untouched); it is left at its final value, printed
at the end, and can be reset from /admin/demo or `POST /admin/clock/reset`."""
import argparse
import os
import re
import sys
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

from pymongo import MongoClient

from . import db
from .core import timeutil
from .core.config import base_url, mongodb_uri
from .core.timeutil import IST
from .services import admin_actions, app_events, engagement, onboarding_form, payments, question_engine as qe, study_nudge
from .services.enrollment import enroll_student
from .services.links import resolve_link
from .services.onboarding_link import latest_sent_url
from .workers import queue, worker

DEFAULT_DEMO_DB = "alcovia_demo"


class DemoRefused(RuntimeError):
    pass


def dev_db_name() -> str:
    return urlsplit(mongodb_uri()).path.lstrip("/") or "alcovia"


def demo_uri(name: str) -> str:
    parts = urlsplit(mongodb_uri())
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, "", ""))


def check_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_]{1,60}", name):
        raise DemoRefused(f"'{name}' is not a valid database name")
    if name == dev_db_name() or not ("demo" in name.lower() or "test" in name.lower()):
        raise DemoRefused(f"Refusing to reset '{name}': the demo database must contain 'demo' or 'test' and differ from the dev database '{dev_db_name()}'")


# ---------------------------------------------------------------- time helpers (in-process twin of the e2e test's Env)
def drain() -> None:
    for _ in range(60):
        if worker.tick() == 0:
            return


def advance_to(target: datetime) -> None:
    """Event-driven fast-forward: land on each due job (+1 s), run the worker, repeat until `target`."""
    for _ in range(5000):
        drain()
        nxt = db.get_db().jobs.find_one({"status": "pending"}, sort=[("run_at", 1)])
        now = timeutil.now()
        stop = target if nxt is None or nxt["run_at"] > target else nxt["run_at"] + timedelta(seconds=1)
        if stop > now:
            timeutil.advance(minutes=(stop - now).total_seconds() / 60)
        if stop >= target:
            drain()
            return


def ist_at(day: int, hour: int, minute: int = 0) -> datetime:
    """`day` = days after the demo's day 1 (the next IST morning after the run starts)."""
    return BASE.replace(hour=hour, minute=minute) + timedelta(days=day)


BASE = datetime(2000, 1, 1, tzinfo=IST)


def start_clock() -> None:
    """Day 1 of the story = the IST date after today, 08:50 (so day-1 sends happen in daytime)."""
    global BASE
    timeutil.reset()
    t = timeutil.to_ist(timeutil.now()) + timedelta(days=1)
    BASE = t.replace(hour=0, minute=0, second=0, microsecond=0)
    timeutil.advance(minutes=(ist_at(0, 8, 50) - timeutil.now()).total_seconds() / 60)


# ---------------------------------------------------------------- people
def pay(tag: str, parent: str, student: str, phone: str = "+919811112345", email: str = "", student_phone: str = ""):
    out = payments.simulate_payment(f"pay_demo_{tag}", parent_name=parent, parent_phone=phone, parent_email=email, student_name=student, student_phone=student_phone)
    assert out["webhook_status"] == 200, out
    from bson import ObjectId
    return ObjectId(out["result"]["student_id"])


def submit_form(sid, student_phone: str = "") -> None:
    url = latest_sent_url(sid)
    res = resolve_link(url.rsplit("/", 1)[1])
    values, errors = onboarding_form.validate({"parent_name": res.student["parent_name"], "student_name": res.student["student_name"], "student_phone": student_phone})
    assert not errors, errors
    onboarding_form.submit_form(res, values)


def answer(sid, upto: int | None = None) -> None:
    """Answer the seeded tree (not preparing for an exam); stop after `upto` questions to leave onboarding half done."""
    n = 0
    while (node := qe.next_question(sid)) is not None and (upto is None or n < upto):
        if node["key"] == "exam_prep":
            value = "no"
        elif node["type"] == "multi_choice":
            value = [node["options"][0]["value"]]
        elif node["type"] == "single_choice":
            value = node["options"][0]["value"]
        else:
            value = "Nothing more, thanks!"
        qe.record_answer(sid, node["key"], value)
        n += 1


def seed(summary: dict) -> None:
    """The story. Every step is a real service call followed by worker ticks as the clock moves."""
    start_clock()
    S = summary["students"]
    # ---- Day 1 morning: four payments + one trial
    esha = pay("esha", "Esha's Mother", "Esha (unresponsive)", "+919811100001", "esha.mom@example.com")
    farhan = pay("farhan", "Farhan's Father", "Farhan (app link sent)", "+919811100002", "farhan.dad@example.com", student_phone="+919822200002")
    ira = pay("ira", "Ira's Mother", "Ira (mid-onboarding)", "+919811100003", "ira.mom@example.com", student_phone="+919822200003")
    om = pay("om", "Om's Father", "Om (onboarded)", "+919811100004", "om.dad@example.com", student_phone="+919822200004")
    trial = enroll_student("trial", "trial:demo-tara", {"name": "Tara's Mother", "phone": "+919811100005", "email": "tara.mom@example.com"}, {"name": "Tara (trial)", "phone": ""}).student["_id"]
    advance_to(ist_at(0, 9, 30))
    # ---- Day 1: forms, installs, first logins
    advance_to(ist_at(0, 10, 30)); submit_form(farhan, "+919822200002")
    advance_to(ist_at(0, 11, 0)); submit_form(ira, "+919822200003"); submit_form(om, "+919822200004")
    advance_to(ist_at(0, 12, 0))
    for sid in (ira, om):
        app_events.record_first_login(sid, "demo-phone")
    answer(ira, upto=3)                                                 # Ira stops half way: "Installed and logged in"
    answer(om)                                                          # Om finishes: Onboarded (no exam branch: she said no)
    advance_to(ist_at(0, 14, 0))
    # ---- Days 2-3: Om logs study sessions; the others are reminded (or not) by the real engine
    study_nudge.ensure_daily_job()
    for day in (1, 2):
        advance_to(ist_at(day, 12, 0)); engagement.record_study_log(om, "Maths practice")
    # ---- Day 3: a paused student (paused straight away, so no reminders ever go out for her)
    advance_to(ist_at(2, 10, 0))
    pia = pay("pia", "Pia's Mother", "Pia (paused)", "+919811100006", "pia.mom@example.com")
    advance_to(ist_at(2, 10, 5)); admin_actions.pause(pia)
    # ---- Day 4 morning: failure cases and the freshest payment
    advance_to(ist_at(3, 9, 0))
    bhavin = pay("bhavin", "Bhavin's Mother", "Bhavin (bad phone)", "+919811110000", "bhavin.mom@example.com")
    bina = pay("bina", "Bina's Father", "Bina (bounced email)", "+919811100008", "bina.dad@bounce.test")
    jay = pay("jay", "Jay's Mother", "Jay (just paid)", "+919811100009", "jay.mom@example.com")
    advance_to(ist_at(3, 11, 0))
    for label, sid, intent in [("Esha (unresponsive)", esha, "escalated: six reminders, then one CRO message"), ("Farhan (app link sent)", farhan, "form done, never installed: install reminders 6/6 then escalated"),
                               ("Ira (mid-onboarding)", ira, "logged in, 3 answers given"), ("Om (onboarded)", om, "onboarded, 2 study logs (day 2 and 3)"),
                               ("Tara (trial)", trial, "trial grant that never answered: form reminders 6/6 then escalated"), ("Pia (paused)", pia, "paused: no reminders"),
                               ("Bhavin (bad phone)", bhavin, "phone ends 0000: SMS and WhatsApp fail, email works"),
                               ("Bina (bounced email)", bina, "email bounces: failed message in attention"), ("Jay (just paid)", jay, "just paid: link sent")]:
        S.append({"name": label, "id": str(sid), "what": intent})


def main(db_name: str | None = None, argv: list[str] | None = None) -> dict:
    """Reset + seed. `db_name` overrides DEMO_DB / the default (used by the smoke test). Returns a summary dict."""
    args = argparse.ArgumentParser(prog="python -m app.demo", description=__doc__.split("\n\n")[0]).parse_args(argv if argv is not None else [])
    name = db_name or os.environ.get("DEMO_DB") or DEFAULT_DEMO_DB
    check_name(name)
    uri = demo_uri(name)
    print(f"Demo database: {name}  (dev database '{dev_db_name()}' is never touched)")
    print(f"Resetting ONLY '{name}': dropping it and seeding fresh data through the real services ...")
    client = MongoClient(uri, serverSelectionTimeoutMS=3000)
    client.drop_database(name)
    client.close()
    from . import main as _main  # noqa: F401  (imports register every job handler)
    db.init_db(uri)
    summary = {"db": name, "students": []}
    try:
        seed(summary)
        d = db.get_db()
        summary |= {"notifications": d.notifications.count_documents({}), "failed": d.notifications.count_documents({"status": "failed"}),
                    "offset_ms": timeutil.get_offset_ms(), "now_ist": timeutil.fmt_ist(timeutil.now())}
    finally:
        db.close()
    return summary


def report(s: dict) -> None:
    print(f"\nSeeded {len(s['students'])} students, {s['notifications']} messages ({s['failed']} failed), all through the real flows:")
    for st in s["students"]:
        print(f"  - {st['name']:<26} {st['what']}\n      /admin/students/{st['id']}")
    print(f"\nApp clock is fast-forwarded: now = {s['now_ist']} (offset {s['offset_ms']} ms, stored in the demo DB). Reset it any time: POST /admin/clock/reset or the Demo tools page.")
    print(f"\nStart the server on this database (from server/):")
    print(f"  PowerShell:  $env:MONGODB_URI='mongodb://localhost:27017/{s['db']}'; .\\.venv\\Scripts\\uvicorn app.main:app")
    print(f"  bash:        MONGODB_URI=mongodb://localhost:27017/{s['db']} ./.venv/Scripts/uvicorn app.main:app")
    print(f"Then open {base_url()}/admin/login (password: the ADMIN_PASSWORD from your .env, default 'admin' if unset) -> Pipeline, Needs attention, Outbox, Demo tools.")


if __name__ == "__main__":
    try:
        summary = main(argv=sys.argv[1:])
    except DemoRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        sys.exit(2)
    report(summary)
