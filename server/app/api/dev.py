"""Admin-only dev helpers (no real provider calls)."""
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ..core.security import require_admin
from ..services import app_events, payments

router = APIRouter(prefix="/admin/dev", dependencies=[Depends(require_admin)])


class SimulatePayment(BaseModel):
    payment_id: str | None = None  # reuse an id to demonstrate idempotent replays
    parent_name: str = "Demo Parent"
    parent_phone: str = "+919811112345"
    parent_email: str = "demo.parent@example.com"
    student_name: str = "Demo Student"
    student_phone: str = ""


@router.post("/simulate-payment")
def simulate_payment(body: SimulatePayment | None = None):
    """Builds a correctly signed payment.captured payload and runs it through the SAME handler the webhook uses."""
    b = body or SimulatePayment()
    raw = payments.build_payload(b.payment_id or f"pay_{uuid.uuid4().hex[:14]}", parent_name=b.parent_name, parent_phone=b.parent_phone,
                                 parent_email=b.parent_email, student_name=b.student_name, student_phone=b.student_phone)
    signature = payments.sign(raw)
    status, result = payments.handle_payment_webhook(raw, signature)
    return {"webhook_status": status, "result": result, "signature": signature, "payload": raw.decode()}


class SimulateFirstLogin(BaseModel):
    student_id: str


@router.post("/simulate-first-login")
def simulate_first_login(body: SimulateFirstLogin):
    """Same service function the app endpoint calls (POST /api/app/first-login), without the app secret."""
    from bson import ObjectId
    from fastapi import HTTPException
    if not ObjectId.is_valid(body.student_id) or len(body.student_id) != 24:
        raise HTTPException(status_code=422, detail="student_id is not valid")
    try:
        return app_events.record_first_login(ObjectId(body.student_id), "admin-simulated")
    except LookupError:
        raise HTTPException(status_code=404, detail="Unknown student")
