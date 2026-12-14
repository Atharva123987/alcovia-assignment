from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse

from ..core.security import require_admin
from ..services import settings as svc

router = APIRouter(prefix="/admin/settings", dependencies=[Depends(require_admin)])


@router.get("")
def read_settings():
    return svc.get_settings()


@router.put("")
@router.post("")
def change_settings(body: dict = Body(...)):
    """Partial update: send only the keys to change. Invalid input => 422 and nothing is written."""
    try:
        return svc.update_settings(body)
    except svc.SettingsError as e:
        return JSONResponse({"detail": e.problems}, status_code=422)
