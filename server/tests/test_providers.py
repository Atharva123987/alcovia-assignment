from datetime import timedelta

import pytest

from app.core import timeutil
from app.services import providers
from app.services.providers import UnknownChannel, send


def rows(database):
    return list(database.notifications.find({}))


@pytest.mark.parametrize("channel,to", [("sms", "+919811112345"), ("whatsapp", "+91 98111 12345"), ("email", "parent@example.com")])
def test_normal_send_records_delivered_row_with_exact_body(database, channel, to):
    body = "Hi Priya,\nclick https://x.test/onboard/abc?x=1&y=2 — ₹499 «done»  "
    r = send(channel, to, body, template_key="link", student_id="s1", idempotency_key="k1")
    assert r["status"] == "delivered" and r["body"] == body            # exact, byte for byte
    assert (r["channel"], r["recipient"], r["template_key"], r["student_id"]) == (channel, to, "link", "s1")
    assert r["attempts"] == 1 and r["failure_reason"] is None
    assert [h["status"] for h in r["status_history"]] == ["sent", "delivered"]
    assert r["created_at"] <= r["sent_at"] <= r["delivered_at"]
    assert database.notifications.count_documents({}) == 1


def test_timestamps_come_from_the_fast_forward_clock(database):
    timeutil.advance(hours=6)
    r = send("sms", "+919811112345", "x", template_key="t", idempotency_key="k")
    assert timedelta(hours=6) - timedelta(seconds=3) < r["created_at"] - timeutil.real_now() < timedelta(hours=6, seconds=3)


@pytest.mark.parametrize("channel,to,reason", [
    ("sms", "+919811110000", "invalid_number"),
    ("whatsapp", "9811110000", "invalid_number"),
    ("sms", "12345", "invalid_number"),
    ("sms", "not-a-number", "invalid_number"),
])
def test_invalid_numbers_fail_permanently_with_reason(database, channel, to, reason):
    r = send(channel, to, "hello", template_key="t", idempotency_key="k")
    assert (r["status"], r["failure_kind"], r["failure_reason"]) == ("failed", "permanent", reason)
    assert "delivered_at" not in r and r["body"] == "hello"


@pytest.mark.parametrize("to", ["a@bounce.test", "A@BOUNCE.TEST"])
def test_bounce_domain_bounces(database, to):
    r = send("email", to, "hello", template_key="t", idempotency_key="k")
    assert (r["status"], r["failure_kind"], r["failure_reason"]) == ("bounced", "permanent", "email_bounced")


def test_malformed_email_is_a_failed_bounce(database):
    r = send("email", "nope", "hello", template_key="t", idempotency_key="k")
    assert r["status"] == "bounced" and r["failure_reason"] == "invalid_email"


def test_9999_fails_transiently_on_first_attempt_only(database):
    first = send("sms", "+919811119999", "hello", template_key="t", idempotency_key="k9")
    assert (first["status"], first["failure_kind"], first["failure_reason"]) == ("failed", "transient", "temporary_gateway_error")
    second = send("sms", "+919811119999", "hello", template_key="t", idempotency_key="k9")  # caller retries (task 05 decides when)
    assert second["status"] == "delivered" and second["attempts"] == 2 and second["failure_reason"] is None
    assert database.notifications.count_documents({}) == 1                       # same outbox row, attempts counted
    assert [h["status"] for h in second["status_history"]] == ["failed", "sent", "delivered"]


def test_9999_is_per_row_not_global(database):
    assert send("sms", "+919811119999", "a", template_key="t", idempotency_key="a")["status"] == "failed"
    assert send("sms", "+919811119999", "b", template_key="t", idempotency_key="b")["status"] == "failed"


@pytest.mark.parametrize("to", [None, "", "   "])
@pytest.mark.parametrize("channel", ["sms", "whatsapp", "email"])
def test_missing_recipient_is_recorded_as_failed_not_skipped(database, channel, to):
    r = send(channel, to, "hello", template_key="t", student_id="s1", idempotency_key="k")
    assert (r["status"], r["failure_kind"], r["failure_reason"]) == ("failed", "permanent", "missing_recipient")
    assert r["body"] == "hello" and r["channel"] == channel and database.notifications.count_documents({}) == 1


def test_unknown_channel_raises_clear_error_and_records_nothing(database):
    with pytest.raises(UnknownChannel) as e:
        send("telegram", "x", "hello", template_key="t")
    assert "telegram" in str(e.value) and "sms, whatsapp, email" in str(e.value)
    assert isinstance(e.value, ValueError) and database.notifications.count_documents({}) == 0


def test_calls_without_a_key_each_get_their_own_row(database):
    for _ in range(3):
        send("sms", "+919811112345", "x", template_key="t")
    assert database.notifications.count_documents({}) == 3


def test_providers_are_dumb_no_dedupe_or_fallback(database):
    # a hard failure on whatsapp does NOT fall back to sms on its own, and nothing is retried automatically
    send("whatsapp", "+919811110000", "x", template_key="t", idempotency_key="k")
    assert [r["channel"] for r in rows(database)] == ["whatsapp"] and rows(database)[0]["attempts"] == 1


def test_outbox_row_has_all_required_fields(database):
    r = send("email", "p@example.com", "b", template_key="link_reminder", student_id="s1", idempotency_key="k")
    for f in ["channel", "recipient", "template_key", "status", "created_at", "body", "failure_reason", "idempotency_key", "attempts"]:
        assert f in r
    assert r["created_at"].tzinfo is not None


def test_reusing_a_key_with_new_body_keeps_original_row_content(database):
    send("sms", "+919811112345", "first", template_key="t", idempotency_key="k")
    r = send("sms", "+919811112345", "second", template_key="t", idempotency_key="k")
    assert r["body"] == "first" and database.notifications.count_documents({}) == 1
