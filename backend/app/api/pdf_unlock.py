"""Saved details for opening locked statements, and a one-off "unlock this PDF".

``user_id`` from the token on every route. Saved details are returned MASKED
only; a password is never echoed, logged or put in an error message.
"""

import asyncio
import logging
import re
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from supabase import Client

from app.core.auth import get_current_user
from app.core.database import get_supabase
from app.services import pdf_unlock as svc

logger = logging.getLogger("tally.pdf_unlock.api")

router = APIRouter(prefix="/api/pdf-unlock", tags=["pdf-unlock"])

_MAX_LIST = 20


class ProfileUpdate(BaseModel):
    """Only the fields sent change. "" or [] clears one."""
    full_name: Optional[str] = Field(default=None, max_length=120)
    dob: Optional[str] = Field(default=None, max_length=10)
    mobile: Optional[str] = Field(default=None, max_length=20)
    pan: Optional[str] = Field(default=None, max_length=12)
    customer_ids: Optional[list[str]] = Field(default=None, max_length=_MAX_LIST)
    account_numbers: Optional[list[str]] = Field(default=None, max_length=_MAX_LIST)
    card_last4: Optional[list[str]] = Field(default=None, max_length=_MAX_LIST)
    formats: Optional[list[str]] = Field(default=None, max_length=_MAX_LIST)
    passwords: Optional[list[str]] = Field(default=None, max_length=_MAX_LIST)


def _view(db: Client, user_id: str) -> dict:
    try:
        svc._fernet()
        enabled, reason = True, None
    except svc.SecretsUnavailable as e:
        enabled, reason = False, str(e)
    profile, learned = svc.load(db, user_id)
    return {"enabled": enabled, "reason": reason,
            "profile": svc.masked(profile, learned),
            "placeholders": svc.PLACEHOLDERS, "common_formats": svc.COMMON_FORMATS}


@router.get("")
@router.get("/", include_in_schema=False)
async def get_profile(user_id: str = Depends(get_current_user), db: Client = Depends(get_supabase)):
    return _view(db, user_id)


@router.put("")
@router.put("/", include_in_schema=False)
async def update_profile(
    request: ProfileUpdate,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    profile, learned = svc.load(db, user_id)
    for k, v in request.model_dump(exclude_unset=True).items():
        if v is not None:
            setattr(profile, k, v)
    bad = [f for f in profile.formats if not svc._PH.search(f)
           or any(n not in svc.PLACEHOLDERS for n in svc._PH.findall(f))]
    if bad:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="A format must use only the listed placeholders, "
                                   "e.g. {NAME4}{DDMM}.")
    try:
        svc.save(db, user_id, profile, learned)
    except svc.SecretsUnavailable as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Date of birth must look like 1999-01-31.")
    return _view(db, user_id)


@router.delete("")
@router.delete("/", include_in_schema=False)
async def forget_profile(user_id: str = Depends(get_current_user), db: Client = Depends(get_supabase)):
    svc.forget(db, user_id)
    return _view(db, user_id)


async def unlock_for_user(db: Client, user_id: str, pdf_bytes: bytes,
                          typed: Optional[str] = None, remember: bool = False
                          ) -> Optional[tuple[bytes, str]]:
    """Try the user's saved details (and a typed password) on a locked PDF.
    Returns (unlocked bytes, label) or None. Shared with the upload pipeline."""
    profile, learned = svc.load(db, user_id)
    tries = svc.candidates(profile, learned, typed=typed)
    got = await asyncio.to_thread(svc.unlock, pdf_bytes, tries)
    if got and got[1] not in ("no password", "not locked"):
        try:
            svc.record_success(db, user_id, got[1], typed=typed, remember=remember)
        except Exception as e:                     # learning is best-effort
            logger.warning("pdf unlock: couldn't record which format worked: %s",
                           type(e).__name__)
    return got


@router.post("/unlock")
async def unlock_pdf(
    file: UploadFile = File(...),
    password: Optional[str] = Form(default=None),
    remember: bool = Form(default=False),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Returns the same PDF with no password on it."""
    data = await file.read()
    if not data.startswith(b"%PDF") and b"%PDF" not in data[:1024]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That isn't a PDF.")
    try:
        got = await unlock_for_user(db, user_id, data, typed=password or None, remember=remember)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Couldn't read that PDF ({type(e).__name__}).")
    if not got:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "wrong_password" if password else "password_required",
                    "message": "None of your saved details opened it. Check the bank's email "
                               "for the password format and add it on this page, or type the "
                               "password."})
    unlocked, label = got
    safe = lambda s: re.sub(r"[^A-Za-z0-9._{} -]", "_", s)[:100]
    name = safe((file.filename or "statement.pdf").rsplit(".", 1)[0]) + "-unlocked.pdf"
    return Response(content=unlocked, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "X-Unlocked-With": safe(label),
                             "Access-Control-Expose-Headers": "X-Unlocked-With"})
