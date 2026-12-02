"""Alerts API — abnormalities Tally raised, for the user to read and settle.

Every route derives ``user_id`` from the token and scopes every read and write by
it: the service-role key bypasses RLS, so this filter is the only wall between
users.
"""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from supabase import Client

from app.core.auth import get_current_user
from app.core.database import get_supabase
from app.services import alerts as svc

logger = logging.getLogger("tally.alerts.api")

router = APIRouter(prefix="/api/alerts", tags=["alerts"])


class UpdateAlertRequest(BaseModel):
    status: Literal["open", "dismissed", "resolved"]
    # "This is normal": never raise this kind of alert about this payee/category again.
    suppress: bool = False


@router.get("")
@router.get("/", include_in_schema=False)
async def list_alerts(
    include_hidden: bool = Query(False),
    include_closed: bool = Query(False),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Open, visible alerts by default, most severe first. ``include_hidden``
    adds the lower-ranked ones a scan stored without showing; ``include_closed``
    adds dismissed/resolved ones."""
    try:
        q = db.table("alerts").select("*").eq("user_id", user_id)
        if not include_closed:
            q = q.eq("status", "open")
        if not include_hidden:
            q = q.eq("visible", True)
        rows = q.order("severity", desc=True).execute().data or []
        hidden = 0
        if not include_hidden:
            hidden = len(db.table("alerts").select("id").eq("user_id", user_id).eq(
                "status", "open").eq("visible", False).execute().data or [])
        return {"data": rows, "count": len(rows), "hidden_open": hidden}
    except Exception as e:
        logger.exception("list alerts failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.post("/scan")
async def scan(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Run the detectors now. Idempotent: an alert already raised (or dismissed)
    is never raised again."""
    try:
        return {"status": "ok", **svc.scan_alerts(db, user_id)}
    except Exception as e:
        logger.exception("alert scan failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.patch("/{alert_id}")
async def update_alert(
    alert_id: str,
    request: UpdateAlertRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    try:
        return svc.update_alert(db, user_id, alert_id, status=request.status,
                                suppress=request.suppress)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("alert update failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
