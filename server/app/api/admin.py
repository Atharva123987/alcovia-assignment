from fastapi import APIRouter, Depends

from ..core.security import require_admin

# Every admin route hangs off this router, so the password check cannot be forgotten per-route.
router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


@router.get("/ping")
def ping():
    return {"admin": True}
