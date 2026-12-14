from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ..services.payments import handle_payment_webhook

router = APIRouter()


@router.post("/webhooks/payment")
async def payment_webhook(request: Request):
    raw = await request.body()  # raw bytes: the signature is over exactly what was sent
    status, body = await run_in_threadpool(handle_payment_webhook, raw, request.headers.get("x-razorpay-signature"))
    return JSONResponse(body, status_code=status)
