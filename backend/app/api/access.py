"""Access / plans API (`/api/access`) — who may use AI, and the owner's AI controls.

  GET  /api/access/me                    everyone: my role, capabilities, AI status
  GET  /api/access/users                 roles.view: every user + their role
  PUT  /api/access/users/{id}/role       roles.grant: set a user's role (bounded)
  GET  /api/access/users/{id}/history    roles.view: that user's role changes
  GET  /api/access/ai/status             ai.models.manage: rotation health
  PUT  /api/access/ai/models             ai.models.manage: reorder/replace rotation
  GET  /api/access/ai/free-models        ai.models.manage: live free models list
  GET  /api/access/ai/keys               ai.models.manage: OpenRouter key usage
  POST /api/access/ai/test               ai.models.manage: one live round-trip

What a role can do lives in `app.core.rbac` only. Owners come from env, so the
API can never create, change or demote one.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from supabase import Client

from app.core import rbac
from app.core.config import get_settings
from app.core.database import get_supabase
from app.core.paging import fetch_all
from app.services import llm_client

router = APIRouter(prefix="/api/access", tags=["access"])

_AI_MESSAGES = {
    "ok": "AI is on for your account.",
    "not_entitled": "AI features are part of the Pro plan. Ask the owner for Pro access.",
    "no_provider": "AI is temporarily unavailable for your plan.",
    "daily_limit": "You've used today's AI allowance. It resets tomorrow.",
}


def _ai_block(user_id: str) -> dict:
    acc = llm_client.access(user_id)
    return {
        "available": acc.allowed,
        "reason": acc.reason,
        "message": _AI_MESSAGES.get(acc.reason, ""),
        "used_today": acc.used_today,
        "daily_limit": acc.daily_limit,
    }


@router.get("/me")
async def my_access(principal: rbac.Principal = Depends(rbac.get_current_principal)):
    return {
        "role": principal.role,
        "source": principal.source,
        "expires_at": principal.expires_at,
        "capabilities": sorted(principal.capabilities),
        "grantable_roles": sorted(rbac.GRANTABLE.get(principal.role, ())),
        "ai": _ai_block(principal.user_id),
    }


# --------------------------------------------------------------------------- #
# Roles
# --------------------------------------------------------------------------- #
@router.get("/users")
@router.get("/users/", include_in_schema=False)
async def list_users(
    principal: rbac.Principal = Depends(rbac.require(rbac.ROLES_VIEW)),
    db: Client = Depends(get_supabase),
):
    users = fetch_all(db.table("users").select("id,email,created_at"))
    roles = {r["user_id"]: r for r in fetch_all(
        db.table("user_roles").select("user_id,role,granted_at,expires_at,note"), order="user_id"
    )}
    owners = get_settings().llm_owner_ids
    out = []
    for u in users:
        uid = str(u["id"])
        if uid.lower() in owners:
            role, source, row = "owner", "env", {}
        else:
            row = roles.get(uid) or {}
            role, _ = rbac.role_from_row(row)
            source = "db" if role != "free" else "default"
        out.append({
            "id": uid,
            "email": u.get("email"),
            "created_at": u.get("created_at"),
            "role": role,
            "source": source,
            "granted_at": row.get("granted_at"),
            "expires_at": row.get("expires_at"),
            "note": row.get("note"),
            "is_me": uid.lower() == principal.user_id,
            "editable": uid.lower() != principal.user_id and rbac.can_grant(principal, role, "free"),
        })
    order = {"owner": 0, "admin": 1, "pro": 2, "free": 3}
    out.sort(key=lambda r: (order.get(r["role"], 9), r.get("email") or ""))
    return {"data": out, "grantable_roles": sorted(rbac.GRANTABLE.get(principal.role, ()))}


class RoleChange(BaseModel):
    role: Literal["admin", "pro", "free"]
    expires_in_days: Optional[int] = Field(None, ge=1, le=3650)
    note: Optional[str] = Field(None, max_length=200)


@router.put("/users/{target_id}/role")
async def set_role(
    target_id: str,
    body: RoleChange,
    principal: rbac.Principal = Depends(rbac.require(rbac.ROLES_GRANT)),
    db: Client = Depends(get_supabase),
):
    target_id = target_id.strip().lower()
    if target_id == principal.user_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't change your own role.")
    if target_id in get_settings().llm_owner_ids:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Owners are set in server config, not here.")

    exists = db.table("users").select("id").eq("id", target_id).limit(1).execute().data
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found.")

    rbac.invalidate(target_id)
    current = rbac.resolve(target_id, db).role
    if not rbac.can_grant(principal, current, body.role):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"A {principal.role} can't change a {current} to {body.role}.",
        )

    expires_at = None
    if body.expires_in_days and body.role != "free":
        expires_at = (datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)).isoformat()

    row = {
        "user_id": target_id,
        "role": body.role,
        "granted_by": principal.user_id,
        "granted_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": expires_at,
        "note": body.note,
    }
    try:
        db.table("user_roles").upsert(row, on_conflict="user_id").execute()
        db.table("user_role_events").insert({
            "user_id": target_id, "old_role": current, "new_role": body.role,
            "actor_id": principal.user_id, "expires_at": expires_at, "note": body.note,
        }).execute()
    except Exception as e:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Roles aren't set up in the database yet (run migration 013): {type(e).__name__}",
        )
    rbac.invalidate(target_id)
    return {"user_id": target_id, "old_role": current, "role": body.role, "expires_at": expires_at}


@router.get("/users/{target_id}/history")
async def role_history(
    target_id: str,
    principal: rbac.Principal = Depends(rbac.require(rbac.ROLES_VIEW)),
    db: Client = Depends(get_supabase),
):
    rows = (
        db.table("user_role_events").select("*").eq("user_id", target_id.strip().lower())
        .order("created_at", desc=True).limit(50).execute().data
        or []
    )
    return {"data": rows}


# --------------------------------------------------------------------------- #
# Owner AI controls
# --------------------------------------------------------------------------- #
_manage = rbac.require(rbac.AI_MODELS_MANAGE)


@router.get("/ai/status")
async def ai_status(principal: rbac.Principal = Depends(_manage)):
    return llm_client.rotation_status()


class ModelOrder(BaseModel):
    models: list[str] = Field(default_factory=list, max_length=20)


@router.put("/ai/models")
async def set_models(body: ModelOrder, principal: rbac.Principal = Depends(_manage)):
    """Replace the rotation (in memory; an empty list restores OPENROUTER_MODELS)."""
    try:
        llm_client.set_model_order(body.models)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return llm_client.rotation_status()


@router.get("/ai/free-models")
async def free_models(principal: rbac.Principal = Depends(_manage)):
    try:
        return {"data": await asyncio.to_thread(llm_client.list_free_models)}
    except Exception as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Couldn't reach OpenRouter: {type(e).__name__}")


@router.get("/ai/keys")
async def key_usage(principal: rbac.Principal = Depends(_manage)):
    return {"data": await asyncio.to_thread(llm_client.owner_key_usage)}


@router.post("/ai/test")
async def ai_test(principal: rbac.Principal = Depends(_manage)):
    started = time.monotonic()
    try:
        out = await llm_client.acomplete(
            "Reply with exactly the word OK.", max_tokens=20, user_id=principal.user_id
        )
        ok, detail = True, out[:80]
    except Exception as e:
        ok, detail = False, str(e)[:300]
    return {
        "ok": ok,
        "detail": detail,
        "ms": round((time.monotonic() - started) * 1000),
        "status": llm_client.rotation_status(),
    }
