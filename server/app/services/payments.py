"""Mock Razorpay payment.captured webhook: signature check + payload -> enrollment.

The signature is HMAC-SHA256 (hex) of the RAW request bytes with the shared secret, sent in the
`X-Razorpay-Signature` header. Always verify against the raw bytes, never re-serialised JSON.
"""
import hashlib
import hmac
import json
import logging

from ..core.config import webhook_secret
from .enrollment import EnrollmentError, enroll_student

log = logging.getLogger("webhook")


def sign(raw: bytes, secret: str | None = None) -> str:
    return hmac.new((secret or webhook_secret()).encode(), raw, hashlib.sha256).hexdigest()


def verify(raw: bytes, signature: str | None, secret: str | None = None) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign(raw, secret).encode(), signature.strip().encode())  # constant time


def build_payload(payment_id: str, *, parent_name: str, parent_phone: str, parent_email: str,
                  student_name: str, student_phone: str = "") -> bytes:
    """A Razorpay-style payment.captured body (used by the dev simulator and tests)."""
    return json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": payment_id, "status": "captured", "amount": 99900, "currency": "INR",
        "notes": {"parent_name": parent_name, "parent_phone": parent_phone, "parent_email": parent_email,
                  "student_name": student_name, "student_phone": student_phone}}}}}).encode()


def handle_payment_webhook(raw: bytes, signature: str | None) -> tuple[int, dict]:
    """Returns (http_status, json_body). Order: authenticate -> parse -> filter event -> enroll."""
    if not verify(raw, signature):
        log.warning("payment webhook rejected: bad or missing signature")
        return 401, {"error": "invalid signature"}
    try:
        evt = json.loads(raw)
        event = evt["event"]
        entity = evt["payload"]["payment"]["entity"]
        if not isinstance(event, str) or not isinstance(entity, dict):
            raise TypeError("unexpected structure")
    except (ValueError, KeyError, TypeError) as e:
        log.warning("payment webhook malformed payload: %s", type(e).__name__)
        return 400, {"error": "malformed payload"}
    if event != "payment.captured":
        return 200, {"ignored": event}
    payment_id = entity.get("id")
    if not isinstance(payment_id, str) or not payment_id.strip():
        log.warning("payment webhook missing payment id")
        return 400, {"error": "missing payment id"}
    notes = entity.get("notes") if isinstance(entity.get("notes"), dict) else {}
    parent = {"name": notes.get("parent_name"), "phone": notes.get("parent_phone") or entity.get("contact"),
              "email": notes.get("parent_email") or entity.get("email")}
    student = {"name": notes.get("student_name"), "phone": notes.get("student_phone")}
    try:
        result = enroll_student("razorpay", payment_id, parent, student)
    except EnrollmentError as e:
        log.warning("payment webhook %s rejected: %s", payment_id, e)
        return 400, {"error": str(e)}
    return 200, {"status": "ok", "student_id": str(result.student["_id"]), "duplicate": not result.created}
