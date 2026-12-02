"""Counterparties — the ontology layer's API (who the money moves between).

Every route derives ``user_id`` from the token and scopes every read and write
by it: the backend's service-role key bypasses RLS, so this filter is the only
thing separating users.
"""

import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import get_current_user
from app.core.database import get_supabase
from app.services import ontology

logger = logging.getLogger("tally.counterparties")

router = APIRouter(prefix="/api/counterparties", tags=["counterparties"])


class UpdateCounterpartyRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    kind: Optional[Literal["business", "person", "self", "unknown"]] = None
    # Empty string clears the role.
    role: Optional[str] = Field(None, max_length=50)
    role_status: Optional[Literal["suggested", "confirmed", "dismissed"]] = None
    default_category_id: Optional[str] = None


class MergeRequest(BaseModel):
    other_id: str


class UpdateObligationRequest(BaseModel):
    status: Literal["confirmed", "dismissed", "suggested"]
    label: Optional[str] = Field(None, min_length=1, max_length=100)
    expected_amount: Optional[float] = Field(None, gt=0)
    expected_day: Optional[int] = Field(None, ge=1, le=31)


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, LookupError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    if isinstance(e, ValueError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.exception("counterparties request failed")
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("")
@router.get("/", include_in_schema=False)
async def list_counterparties(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Every counterparty with live totals, its role (suggested or confirmed) and
    the evidence behind a suggestion. Biggest money flow first."""
    try:
        g = ontology.load_graph(db, user_id)
        rows = ontology.graph_view(g)
        return {
            "data": rows,
            "count": len(rows),
            "to_review": sum(1 for r in rows if r["role_status"] == "suggested"),
        }
    except Exception as e:
        raise _fail(e)


@router.post("/sync")
async def sync(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """(Re)build counterparties and suggestions from the user's transactions.
    Idempotent; never overwrites a confirmed or dismissed decision."""
    try:
        return {"status": "ok", **ontology.sync_counterparties(db, user_id)}
    except Exception as e:
        raise _fail(e)


@router.get("/obligations")
async def list_obligations(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Recurring commitments (rent, subscriptions), suggested and confirmed,
    with what they add up to per month."""
    try:
        obs = db.table("obligations").select(
            "*,counterparties(name,role)"
        ).eq("user_id", user_id).neq("status", "dismissed").order(
            "expected_amount", desc=True
        ).execute().data or []
        confirmed = sum(float(o["expected_amount"]) for o in obs if o["status"] == "confirmed")
        return {"data": obs, "count": len(obs), "confirmed_monthly_total": round(confirmed, 2)}
    except Exception as e:
        raise _fail(e)


@router.patch("/obligations/{obligation_id}")
async def update_obligation(
    obligation_id: str,
    request: UpdateObligationRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    try:
        patch = request.model_dump(exclude_none=True)
        res = db.table("obligations").update(patch).eq("id", obligation_id).eq(
            "user_id", user_id).execute()
        if not res.data:
            raise LookupError("obligation not found")
        return {"data": res.data[0]}
    except Exception as e:
        raise _fail(e)


@router.patch("/{counterparty_id}")
async def update_counterparty(
    counterparty_id: str,
    request: UpdateCounterpartyRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Confirm, correct or dismiss what a counterparty is. Setting a category (or
    confirming a role that implies one, e.g. landlord → Rent) re-files every
    transaction under every spelling of this party and teaches future imports."""
    try:
        return ontology.confirm_counterparty(
            db, user_id, counterparty_id,
            name=request.name, kind=request.kind, role=request.role,
            role_status=request.role_status,
            default_category_id=request.default_category_id,
        )
    except Exception as e:
        raise _fail(e)


@router.post("/{counterparty_id}/merge")
async def merge(
    counterparty_id: str,
    request: MergeRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Fold ``other_id`` into this counterparty (e.g. "MrSUNILKUMAR…" and
    "SUNILKUMAR…" are the same person)."""
    try:
        return ontology.merge_counterparties(db, user_id, counterparty_id, request.other_id)
    except Exception as e:
        raise _fail(e)
