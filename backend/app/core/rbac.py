"""Role-based access control for paid/limited resources (today: the AI keys).

One question this module answers: *what may this user do?* Everything else
(llm_client, /api/access, the frontend) asks here instead of re-deciding.

Roles (lowest → highest):
  free   default for everyone. The whole app works; AI features fall back to the
         deterministic (non-LLM) output.
  pro    AI on the PRO key pool, capped per day (LLM_PRO_DAILY_LIMIT).
  admin  pro + may grant/revoke `pro`/`free` for others.
  owner  AI on the OWNER key pool (the free OpenRouter keys), uncapped; may grant
         `admin` too, and manage the model rotation. Owners come ONLY from the
         LLM_OWNER_USER_IDS env var — never from the DB — so a bad row or an
         over-reaching admin can't mint an owner, and the owner can't be locked out.

Resolution is fail-closed: unknown user, missing table, DB error, expired grant
→ `free`. Lookups are cached briefly (RBAC_CACHE_SECONDS) so a revoke lands fast.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from fastapi import Depends, HTTPException, status

from app.core.auth import get_current_user
from app.core.config import get_settings

logger = logging.getLogger("tally.rbac")

ROLES = ("free", "pro", "admin", "owner")
STORED_ROLES = ("free", "pro", "admin")  # owner is env-only

# Capabilities — the only thing call sites should check.
AI_USE = "ai.use"                    # may call the LLM at all
AI_OWNER_KEYS = "ai.owner_keys"      # draws on the owner key pool (else pro pool)
AI_UNLIMITED = "ai.unlimited"        # not subject to the daily cap
AI_MODELS_MANAGE = "ai.models.manage"  # see/reorder the model rotation, key usage
ROLES_VIEW = "roles.view"            # list who has which role
ROLES_GRANT = "roles.grant"          # change someone's role (bounded by GRANTABLE)

CAPABILITIES: dict[str, frozenset[str]] = {
    "free": frozenset(),
    "pro": frozenset({AI_USE}),
    "admin": frozenset({AI_USE, ROLES_VIEW, ROLES_GRANT}),
    "owner": frozenset({AI_USE, AI_OWNER_KEYS, AI_UNLIMITED, AI_MODELS_MANAGE,
                        ROLES_VIEW, ROLES_GRANT}),
}

# Which roles each role may hand out (and take away). Nobody grants `owner`.
GRANTABLE: dict[str, frozenset[str]] = {
    "owner": frozenset({"admin", "pro", "free"}),
    "admin": frozenset({"pro", "free"}),
}


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str
    source: str  # "env" | "db" | "default"
    expires_at: Optional[str] = None
    capabilities: frozenset[str] = field(default_factory=frozenset)

    def can(self, capability: str) -> bool:
        return capability in self.capabilities


def _principal(user_id: str, role: str, source: str, expires_at: Optional[str] = None) -> Principal:
    return Principal(user_id, role, source, expires_at, CAPABILITIES.get(role, frozenset()))


# --- cache -------------------------------------------------------------------
_cache: dict[str, tuple[float, Principal]] = {}
_cache_lock = threading.Lock()


def invalidate(user_id: Optional[str] = None) -> None:
    """Drop cached roles (one user, or everyone). Called after every grant."""
    with _cache_lock:
        if user_id is None:
            _cache.clear()
        else:
            _cache.pop(str(user_id).lower(), None)


def _parse_ts(value: object) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _db_role(user_id: str, db=None) -> tuple[str, Optional[str]]:
    """(role, expires_at) from user_roles. Any failure → ('free', None)."""
    try:
        if db is None:
            from app.core.database import get_supabase_client

            db = get_supabase_client()
        rows = (
            db.table("user_roles").select("role,expires_at")
            .eq("user_id", user_id).limit(1).execute().data
            or []
        )
    except Exception as e:  # missing table, network, ... → fail closed
        logger.warning("[rbac] role lookup failed for %s (%s) — treating as free", user_id, type(e).__name__)
        return "free", None
    return role_from_row(rows[0] if rows else None)


def role_from_row(row: Optional[dict]) -> tuple[str, Optional[str]]:
    """(role, expires_at) for a user_roles row; unknown/expired/absent → free."""
    if not row:
        return "free", None
    role = row.get("role")
    expires = row.get("expires_at")
    if role not in STORED_ROLES:
        return "free", None
    exp = _parse_ts(expires)
    if exp is not None and exp <= datetime.now(timezone.utc):
        return "free", None
    return role, expires


def resolve(user_id: Optional[str], db=None) -> Principal:
    """Who is this user, in RBAC terms. Never raises; fail-closed to free."""
    if not user_id:
        return _principal("", "free", "default")
    uid = str(user_id).lower()
    settings = get_settings()
    if uid in settings.llm_owner_ids:
        return _principal(uid, "owner", "env")

    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(uid)
        if hit and hit[0] > now:
            return hit[1]

    role, expires = _db_role(uid, db)
    p = _principal(uid, role, "db" if role != "free" else "default", expires)
    with _cache_lock:
        _cache[uid] = (now + max(0, settings.rbac_cache_seconds), p)
    return p


def can(user_id: Optional[str], capability: str) -> bool:
    return resolve(user_id).can(capability)


def can_grant(actor: Principal, target_current_role: str, new_role: str) -> bool:
    """An actor may move a target FROM its current role TO new_role only if both
    are within what the actor may grant (so an admin can't demote another admin
    or an owner, and nobody can create an owner)."""
    allowed = GRANTABLE.get(actor.role, frozenset())
    return new_role in allowed and target_current_role in allowed


# --- FastAPI dependency ------------------------------------------------------
async def get_current_principal(user_id: str = Depends(get_current_user)) -> Principal:
    return resolve(user_id)


def require(capability: str) -> Callable:
    """Dependency factory: 403 unless the caller has ``capability``."""

    async def _dep(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.can(capability):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your plan doesn't include this. Ask for Pro access.",
            )
        return principal

    return _dep
