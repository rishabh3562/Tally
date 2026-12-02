"""Budgets API — monthly limits per category, judged against the data's coverage.

``user_id`` from the token on every route; categories must be built-in or the
caller's own.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import get_current_user
from app.core.database import get_supabase
from app.services import budgets as svc

logger = logging.getLogger("tally.budgets.api")

router = APIRouter(prefix="/api/budgets", tags=["budgets"])


class BudgetRequest(BaseModel):
    category_id: str
    monthly_limit: float = Field(gt=0, le=1e9)


def _run(fn, *a, **k):
    try:
        return fn(*a, **k)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.exception("budget operation failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("")
@router.get("/", include_in_schema=False)
async def get_budgets(
    month: Optional[str] = Query(None, description="YYYY-MM; default: latest month with data"),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    return _run(svc.status, db, user_id, month)


@router.put("")
@router.put("/", include_in_schema=False)
async def put_budget(request: BudgetRequest, user_id: str = Depends(get_current_user),
                     db: Client = Depends(get_supabase)):
    return _run(svc.set_budget, db, user_id, request.category_id, request.monthly_limit)


@router.delete("/{category_id}")
async def delete_budget(category_id: str, user_id: str = Depends(get_current_user),
                        db: Client = Depends(get_supabase)):
    _run(svc.delete_budget, db, user_id, category_id)
    return {"deleted": True}
