"""Ledger API — splits and settle-ups the user recorded with people.

``user_id`` always comes from the token; every id in a request is checked to
belong to the caller (LookupError -> 404). Bad amounts / double-recording -> 400.
"""

import datetime
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import get_current_user
from app.core.database import get_supabase
from app.services import ledger as svc

logger = logging.getLogger("tally.ledger.api")

router = APIRouter(prefix="/api/ledger", tags=["ledger"])


class SplitRequest(BaseModel):
    transaction_id: str
    counterparty_id: str
    their_share: float = Field(gt=0, le=1e9)
    note: Optional[str] = Field(default=None, max_length=300)


class SettleRequest(BaseModel):
    transaction_id: str
    counterparty_id: str
    note: Optional[str] = Field(default=None, max_length=300)


class IouRequest(BaseModel):
    counterparty_id: str
    direction: Literal["they_owe", "i_owe"]
    amount: float = Field(gt=0, le=1e9)
    date: datetime.date
    note: Optional[str] = Field(default=None, max_length=300)


class RentAlertSplitRequest(BaseModel):
    counterparty_id: str


def _run(fn, *a, **k):
    try:
        return fn(*a, **k)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("ledger operation failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("")
@router.get("/", include_in_schema=False)
async def get_balances(
    counterparty_id: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    return _run(svc.balances, db, user_id, counterparty_id)


@router.post("/split")
async def split(request: SplitRequest, user_id: str = Depends(get_current_user),
                db: Client = Depends(get_supabase)):
    return _run(svc.record_split, db, user_id, transaction_id=request.transaction_id,
                counterparty_id=request.counterparty_id, their_share=request.their_share,
                note=request.note)


@router.post("/settle")
async def settle(request: SettleRequest, user_id: str = Depends(get_current_user),
                 db: Client = Depends(get_supabase)):
    return _run(svc.record_settlement, db, user_id, transaction_id=request.transaction_id,
                counterparty_id=request.counterparty_id, note=request.note)


@router.post("/iou")
async def iou(request: IouRequest, user_id: str = Depends(get_current_user),
              db: Client = Depends(get_supabase)):
    return _run(svc.record_iou, db, user_id, counterparty_id=request.counterparty_id,
                direction=request.direction, amount=request.amount, date=request.date,
                note=request.note)


@router.post("/from-alert/{alert_id}")
async def from_rent_alert(alert_id: str, request: RentAlertSplitRequest,
                          user_id: str = Depends(get_current_user),
                          db: Client = Depends(get_supabase)):
    return _run(svc.record_rent_alert_as_split, db, user_id, alert_id, request.counterparty_id)


@router.delete("/{entry_id}")
async def delete(entry_id: str, user_id: str = Depends(get_current_user),
                 db: Client = Depends(get_supabase)):
    _run(svc.delete_entry, db, user_id, entry_id)
    return {"deleted": True}
