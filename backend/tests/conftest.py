"""Suite-wide guards: no real database, fresh RBAC/LLM state per test.

RBAC resolves a user's role from `user_roles` via the service-role client. A
test that reaches an un-stubbed LLM call site would otherwise query the LIVE
Supabase project (and hang if the free-tier project is paused). Patching the
client FACTORY — not `rbac._db_role` — keeps the fail-closed path real: the
lookup raises and the user is treated as `free`, exactly as in production when
the DB is unreachable.
"""

import pytest

from app.core import database, rbac
from app.services import llm_client


def _no_live_db(*a, **k):
    raise RuntimeError("tests must not touch the live Supabase project")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(database, "get_supabase_client", _no_live_db)
    rbac.invalidate()
    llm_client._usage.clear()
    yield
    rbac.invalidate()
    llm_client._usage.clear()
