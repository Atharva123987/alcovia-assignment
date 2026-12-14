from fastapi import APIRouter

from ..db import get_db

router = APIRouter()


@router.get("/health")
def health():
    get_db().command("ping")
    return {"status": "ok"}
