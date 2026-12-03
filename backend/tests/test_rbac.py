"""RBAC: who may use the server's AI keys, and who may grant what.

The owner's OpenRouter keys are a shared, rate-limited, owner-paid resource, so
every rule here is fail-closed: unknown → free, missing table → free, expired →
free, and nothing in the database can make someone an owner.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api import access as api
from app.core import rbac
from app.core.config import get_settings
from app.services import llm_client
from tests.test_counterparties_isolation import _FakeDB

OWNER = "00000000-0000-0000-0000-0000000000aa"
ADMIN = "00000000-0000-0000-0000-0000000000bb"
PRO = "00000000-0000-0000-0000-0000000000cc"
FREE = "00000000-0000-0000-0000-0000000000dd"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_owner_user_ids", OWNER)
    monkeypatch.setattr(s, "openrouter_api_key", "sk-or-owner-key-1234567890")
    monkeypatch.setattr(s, "openrouter_api_keys", "")
    monkeypatch.setattr(s, "pro_openrouter_api_keys", "")
    monkeypatch.setattr(s, "gemini_api_keys", "")
    monkeypatch.setattr(s, "llm_pro_daily_limit", 3)
    rbac.invalidate()
    llm_client._usage.clear()
    yield
    rbac.invalidate()
    llm_client._usage.clear()


def _store(**extra_roles):
    future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    roles = [
        {"user_id": ADMIN, "role": "admin", "expires_at": None},
        {"user_id": PRO, "role": "pro", "expires_at": future},
    ]
    return {
        "users": [{"id": u, "email": f"{u[-2:]}@x.test", "created_at": "2026-01-01"}
                  for u in (OWNER, ADMIN, PRO, FREE)],
        "user_roles": roles,
        "user_role_events": [],
    }


def _use_db(monkeypatch, db):
    monkeypatch.setattr(rbac, "_db_role", lambda uid, _db=None: rbac.role_from_row(
        next((r for r in db.store["user_roles"] if r["user_id"] == uid), None)))


# --- resolution --------------------------------------------------------------
def test_owner_comes_from_env_only(monkeypatch):
    db = _FakeDB(_store())
    db.store["user_roles"].append({"user_id": FREE, "role": "owner", "expires_at": None})
    _use_db(monkeypatch, db)
    assert rbac.resolve(OWNER).role == "owner"
    assert rbac.resolve(OWNER).source == "env"
    # An 'owner' row in the DB is ignored, not honoured.
    assert rbac.resolve(FREE).role == "free"


def test_unknown_missing_and_expired_are_free(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("relation user_roles does not exist")

    class _Broken:
        def table(self, name):
            raise RuntimeError("relation user_roles does not exist")

    assert rbac.resolve(None).role == "free"
    assert rbac.resolve(FREE, _Broken()).role == "free"
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert rbac.role_from_row({"role": "pro", "expires_at": past})[0] == "free"
    assert rbac.role_from_row({"role": "superuser"})[0] == "free"


def test_capabilities_by_role():
    assert rbac.CAPABILITIES["free"] == frozenset()
    assert rbac.AI_USE in rbac.CAPABILITIES["pro"]
    assert rbac.AI_OWNER_KEYS not in rbac.CAPABILITIES["pro"]
    assert rbac.AI_OWNER_KEYS not in rbac.CAPABILITIES["admin"]
    assert rbac.AI_OWNER_KEYS in rbac.CAPABILITIES["owner"]


def test_grant_bounds():
    owner = rbac._principal(OWNER, "owner", "env")
    admin = rbac._principal(ADMIN, "admin", "db")
    assert rbac.can_grant(owner, "free", "admin")
    assert rbac.can_grant(admin, "free", "pro")
    assert not rbac.can_grant(admin, "free", "admin")    # can't mint peers
    assert not rbac.can_grant(admin, "admin", "free")    # can't demote peers
    assert not rbac.can_grant(owner, "free", "owner")    # nobody mints owners


# --- AI gating ---------------------------------------------------------------
def test_only_the_owner_gets_the_owner_keys(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    assert llm_client.access(OWNER).allowed and llm_client.access(OWNER).pool == "owner"
    assert llm_client.access(FREE).reason == "not_entitled"
    assert llm_client.access(None).reason == "not_entitled"
    # Pro is entitled, but there is no PRO pool, so it does NOT fall through to
    # the owner's keys.
    assert llm_client.access(PRO).allowed is False
    assert llm_client.access(PRO).reason == "no_provider"
    assert llm_client.is_available(PRO) is False


def test_free_user_complete_raises_without_any_http(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    monkeypatch.setattr(llm_client.requests, "post", lambda *a, **k: pytest.fail("network used"))
    with pytest.raises(llm_client.AIAccessDenied):
        llm_client.complete("hi", user_id=FREE)
    with pytest.raises(llm_client.LLMUnavailable):  # subclass → callers degrade
        llm_client.complete("hi", user_id=PRO)


def test_pro_pool_and_daily_cap(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    s = get_settings()
    monkeypatch.setattr(s, "pro_openrouter_api_keys", "sk-or-pro-key-0987654321")
    used_keys = []
    monkeypatch.setattr(llm_client, "_openrouter",
                        lambda keys, *a, **k: used_keys.append(tuple(keys)) or "ok")
    for _ in range(3):
        assert llm_client.complete("hi", user_id=PRO) == "ok"
    assert set(used_keys) == {("sk-or-pro-key-0987654321",)}
    assert llm_client.access(PRO).reason == "daily_limit"
    with pytest.raises(llm_client.AIAccessDenied):
        llm_client.complete("hi", user_id=PRO)
    # The owner is never capped.
    for _ in range(5):
        llm_client.complete("hi", user_id=OWNER)
    assert ("sk-or-owner-key-1234567890",) in used_keys


# --- API ---------------------------------------------------------------------
def _p(uid, role):
    return rbac._principal(uid, role, "env" if role == "owner" else "db")


async def test_free_user_cannot_reach_grant_endpoint():
    dep = rbac.require(rbac.ROLES_GRANT)
    with pytest.raises(HTTPException) as e:
        await dep(principal=_p(FREE, "free"))
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        await dep(principal=_p(PRO, "pro"))


async def test_owner_grants_pro_and_it_is_audited(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    out = await api.set_role(FREE, api.RoleChange(role="pro", expires_in_days=30, note="friend"),
                             principal=_p(OWNER, "owner"), db=db)
    assert out["old_role"] == "free" and out["role"] == "pro" and out["expires_at"]
    assert rbac.resolve(FREE).role == "pro"
    ev = db.store["user_role_events"][-1]
    assert (ev["user_id"], ev["old_role"], ev["new_role"], ev["actor_id"]) == (FREE, "free", "pro", OWNER)


async def test_admin_cannot_mint_admin_or_touch_owner_or_self(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    admin = _p(ADMIN, "admin")
    with pytest.raises(HTTPException) as e:
        await api.set_role(FREE, api.RoleChange(role="admin"), principal=admin, db=db)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        await api.set_role(OWNER, api.RoleChange(role="free"), principal=admin, db=db)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        await api.set_role(ADMIN, api.RoleChange(role="pro"), principal=admin, db=db)
    assert e.value.status_code == 400
    # But an admin may hand out pro.
    await api.set_role(FREE, api.RoleChange(role="pro"), principal=admin, db=db)
    assert rbac.resolve(FREE).role == "pro"


async def test_me_reports_role_and_ai_reason(monkeypatch):
    db = _FakeDB(_store())
    _use_db(monkeypatch, db)
    me = await api.my_access(principal=rbac.resolve(FREE))
    assert me["role"] == "free" and me["ai"]["available"] is False
    assert "Pro" in me["ai"]["message"]
    me = await api.my_access(principal=rbac.resolve(OWNER))
    assert me["role"] == "owner" and me["ai"]["available"] is True
    assert rbac.AI_MODELS_MANAGE in me["capabilities"]
