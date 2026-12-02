"""Two-user isolation for the ontology endpoints (counterparties / obligations).

The service-role key bypasses RLS, so the user_id filter in each query is the only
wall between users. These run the real endpoint code against an in-memory fake
that APPLIES filters on reads AND writes: a user must never see, change, merge or
re-file another user's counterparties, and a cross-user attempt must 404 with no
row changed.
"""

import copy
import itertools

import pytest
from fastapi import HTTPException

from app.api import counterparties as api

_ids = itertools.count(1)


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, store, name):
        self._store, self._name = store, name
        self._filters = []
        self._op, self._payload = "select", None

    # --- builders -------------------------------------------------------
    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self._filters.append(lambda r, c=col, v=val: r.get(c) == v)
        return self

    def neq(self, col, val):
        self._filters.append(lambda r, c=col, v=val: r.get(c) != v)
        return self

    def in_(self, col, vals):
        vals = set(vals)
        self._filters.append(lambda r, c=col: r.get(c) in vals)
        return self

    def or_(self, expr, *a, **k):
        # Only the categories "system OR mine" form is used: user_id.is.null,user_id.eq.X
        uid = expr.split("user_id.eq.")[-1]
        self._filters.append(lambda r: r.get("user_id") in (None, uid))
        return self

    def is_(self, col, val):
        want = None if val in (None, "null") else val
        self._filters.append(lambda r, c=col: r.get(c) == want)
        return self

    @property
    def not_(self):
        q = self

        class _Not:
            def is_(self, col, val):
                want = None if val in (None, "null") else val
                q._filters.append(lambda r, c=col: r.get(c) != want)
                return q
        return _Not()

    def order(self, *a, **k):
        return self

    def range(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def update(self, patch):
        self._op, self._payload = "update", patch
        return self

    def insert(self, rows):
        self._op, self._payload = "insert", rows
        return self

    def upsert(self, rows, **k):
        self._op, self._payload = "insert", rows
        return self

    def delete(self):
        self._op = "delete"
        return self

    # --- execution ------------------------------------------------------
    def _match(self, r):
        return all(f(r) for f in self._filters)

    def execute(self):
        table = self._store.setdefault(self._name, [])
        if self._op == "insert":
            rows = self._payload if isinstance(self._payload, list) else [self._payload]
            out = []
            for r in rows:
                r = {"id": f"new-{next(_ids)}", **copy.deepcopy(r)}
                r.setdefault("kind", "unknown")
                table.append(r)
                out.append(r)
            return _Result(out)
        hit = [r for r in table if self._match(r)]
        if self._op == "update":
            for r in hit:
                r.update(self._payload)
            return _Result(hit)
        if self._op == "delete":
            self._store[self._name] = [r for r in table if not self._match(r)]
            return _Result(hit)
        return _Result([copy.deepcopy(r) for r in hit])


class _FakeDB:
    def __init__(self, store):
        self.store = store

    def table(self, name):
        return _Query(self.store, name)


def _store():
    return {
        "categories": [{"id": "c-rent", "name": "Rent", "user_id": None},
                       {"id": "c-b-own", "name": "B's own", "user_id": "B"}],
        "transactions": [
            {"id": "ta", "user_id": "A", "date": "2026-04-03", "amount": 10500,
             "raw_merchant": "LANDLORDA", "category_id": None},
            {"id": "tb", "user_id": "B", "date": "2026-04-03", "amount": 9000,
             "raw_merchant": "LANDLORDB", "category_id": None},
        ],
        "counterparties": [
            {"id": "cp-a", "user_id": "A", "name": "LANDLORDA", "kind": "unknown",
             "role": "landlord", "role_status": "suggested"},
            {"id": "cp-b", "user_id": "B", "name": "LANDLORDB", "kind": "unknown",
             "role": "landlord", "role_status": "suggested"},
        ],
        "counterparty_aliases": [
            {"user_id": "A", "counterparty_id": "cp-a", "alias_key": "LANDLORDA",
             "raw_example": "LANDLORDA"},
            {"user_id": "B", "counterparty_id": "cp-b", "alias_key": "LANDLORDB",
             "raw_example": "LANDLORDB"},
        ],
        "obligations": [
            {"id": "ob-b", "user_id": "B", "counterparty_id": "cp-b", "label": "Rent",
             "expected_amount": 9000, "status": "suggested"},
        ],
        "learning_records": [],
    }


async def test_list_shows_only_own_counterparties():
    db = _FakeDB(_store())
    out = await api.list_counterparties(user_id="A", db=db)
    assert [r["id"] for r in out["data"]] == ["cp-a"]
    assert out["data"][0]["out_total"] == 10500     # B's 9000 not counted


async def test_obligations_list_is_scoped():
    db = _FakeDB(_store())
    out = await api.list_obligations(user_id="A", db=db)
    assert out["count"] == 0                       # B's obligation invisible to A


async def test_cannot_confirm_another_users_counterparty():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.update_counterparty(
            "cp-b", api.UpdateCounterpartyRequest(role="landlord", role_status="confirmed"),
            user_id="A", db=db)
    assert e.value.status_code == 404
    b = next(c for c in db.store["counterparties"] if c["id"] == "cp-b")
    assert b["role_status"] == "suggested"         # untouched
    assert all(t["category_id"] is None for t in db.store["transactions"])


async def test_confirming_landlord_refiles_only_own_rows_as_rent():
    db = _FakeDB(_store())
    out = await api.update_counterparty(
        "cp-a", api.UpdateCounterpartyRequest(role="landlord", role_status="confirmed"),
        user_id="A", db=db)
    assert out["transactions_updated"] == 1
    tx = {t["id"]: t["category_id"] for t in db.store["transactions"]}
    assert tx == {"ta": "c-rent", "tb": None}      # B's landlord payment untouched
    learned = [{k: r[k] for k in ("user_id", "raw_merchant", "category_id", "source")}
               for r in db.store["learning_records"]]
    assert learned == [{"user_id": "A", "raw_merchant": "LANDLORDA",
                        "category_id": "c-rent", "source": "user"}]


async def test_cannot_use_another_users_private_category():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.update_counterparty(
            "cp-a", api.UpdateCounterpartyRequest(default_category_id="c-b-own"),
            user_id="A", db=db)
    assert e.value.status_code == 404


async def test_cannot_merge_across_users():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.merge("cp-a", api.MergeRequest(other_id="cp-b"), user_id="A", db=db)
    assert e.value.status_code == 404
    assert {c["id"] for c in db.store["counterparties"]} == {"cp-a", "cp-b"}
    assert {a["counterparty_id"] for a in db.store["counterparty_aliases"]} == {"cp-a", "cp-b"}


async def test_cannot_update_another_users_obligation():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.update_obligation(
            "ob-b", api.UpdateObligationRequest(status="dismissed"), user_id="A", db=db)
    assert e.value.status_code == 404
    assert db.store["obligations"][0]["status"] == "suggested"


async def test_sync_reads_and_writes_only_own_data():
    store = _store()
    store["counterparties"] = [c for c in store["counterparties"] if c["user_id"] == "B"]
    store["counterparty_aliases"] = [a for a in store["counterparty_aliases"] if a["user_id"] == "B"]
    db = _FakeDB(store)
    await api.sync(user_id="A", db=db)
    a_cps = [c for c in db.store["counterparties"] if c["user_id"] == "A"]
    assert [c["name"] for c in a_cps] == ["LANDLORDA"]
    assert all(a["user_id"] == "A" for a in db.store["counterparty_aliases"]
               if a["counterparty_id"] == a_cps[0]["id"])
    b = next(c for c in db.store["counterparties"] if c["id"] == "cp-b")
    assert b["name"] == "LANDLORDB"                # B's untouched


# ---------------------------------------------------------------- chat tools

from app.services import chat_tools  # noqa: E402


def test_chat_get_people_is_scoped_and_matches_any_spelling():
    store = _store()
    store["counterparty_aliases"].append(
        {"user_id": "A", "counterparty_id": "cp-a", "alias_key": "LANDLORDAOLD",
         "raw_example": "Landlord A Old"})
    db = _FakeDB(store)
    out = chat_tools.get_people(db, "A", name="landlord a old")
    assert [p["name"] for p in out["people"]] == ["LANDLORDA"]
    assert out["people"][0]["paid_to_them"] == 10500
    assert out["people"][0]["role_status"] == "suggested"   # the model must hedge
    assert chat_tools.get_people(db, "A", name="LANDLORDB")["people"] == []


def test_chat_get_people_by_role_skips_dismissed():
    store = _store()
    store["counterparties"][0]["role_status"] = "dismissed"
    db = _FakeDB(store)
    assert chat_tools.get_people(db, "A", role="landlord")["people"] == []


def test_chat_monthly_commitments_scoped_and_split_by_status():
    store = _store()
    store["obligations"] += [
        {"id": "ob-a1", "user_id": "A", "counterparty_id": "cp-a", "label": "Rent",
         "expected_amount": 10500, "expected_day": 3, "status": "confirmed",
         "counterparties": {"name": "LANDLORDA"}},
        {"id": "ob-a2", "user_id": "A", "counterparty_id": "cp-a", "label": "Milk",
         "expected_amount": 900, "expected_day": 1, "status": "suggested",
         "counterparties": {"name": "LANDLORDA"}},
    ]
    out = chat_tools.get_monthly_commitments(_FakeDB(store), "A")
    assert out["confirmed_monthly_total"] == 10500
    assert [s["label"] for s in out["suggested_unconfirmed"]] == ["Milk"]


def test_chat_two_way_ignores_shops_with_refunds():
    store = _store()
    store["transactions"] += [
        {"id": "t1", "user_id": "A", "date": "2026-04-05", "amount": -200,
         "raw_merchant": "LANDLORDA", "category_id": None},
        {"id": "t2", "user_id": "A", "date": "2026-04-05", "amount": 500,
         "raw_merchant": "SHOPX", "category_id": None},
        {"id": "t3", "user_id": "A", "date": "2026-04-06", "amount": -158,
         "raw_merchant": "SHOPX", "category_id": None},
    ]
    store["counterparties"].append({"id": "cp-shop", "user_id": "A", "name": "SHOPX",
                                    "kind": "business"})
    store["counterparty_aliases"].append({"user_id": "A", "counterparty_id": "cp-shop",
                                          "alias_key": "SHOPX", "raw_example": "SHOPX"})
    out = chat_tools.get_people(_FakeDB(store), "A", two_way=True)
    assert [p["name"] for p in out["people"]] == ["LANDLORDA"]
    assert out["people"][0]["net_paid"] == 10300


async def test_confirming_a_category_never_overrides_a_spelling_the_user_decided():
    """One counterparty folds many spellings (every Amazon variant). If the user
    already filed one spelling differently, confirming a category for the whole
    party must leave that spelling — and its decision record — alone."""
    store = _store()
    store["categories"].append({"id": "c-groc", "name": "Groceries", "user_id": None})
    store["categories"].append({"id": "c-shop", "name": "Shopping", "user_id": None})
    store["transactions"] += [
        {"id": "am1", "user_id": "A", "date": "2026-04-01", "amount": 400,
         "raw_merchant": "AmazonIndia", "category_id": None},
        {"id": "am2", "user_id": "A", "date": "2026-04-02", "amount": 300,
         "raw_merchant": "AmazonPayGroceries", "category_id": "c-groc"},
    ]
    store["counterparties"].append({"id": "cp-am", "user_id": "A", "name": "Amazon",
                                    "kind": "business"})
    store["counterparty_aliases"] += [
        {"user_id": "A", "counterparty_id": "cp-am", "alias_key": k, "raw_example": k}
        for k in ("AMAZON", "AMAZONINDIA", "AMAZONPAYGROCERIES")]
    store["learning_records"].append({"id": "lr1", "user_id": "A",
                                      "raw_merchant": "AmazonPayGroceries",
                                      "category_id": "c-groc", "source": "user"})
    db = _FakeDB(store)
    out = await api.update_counterparty(
        "cp-am", api.UpdateCounterpartyRequest(default_category_id="c-shop"),
        user_id="A", db=db)
    assert out["skipped_user_decisions"] == ["AmazonPayGroceries"]
    tx = {t["id"]: t["category_id"] for t in db.store["transactions"]}
    assert tx["am1"] == "c-shop" and tx["am2"] == "c-groc"
    lr = {r["raw_merchant"]: r["category_id"] for r in db.store["learning_records"]}
    assert lr["AmazonPayGroceries"] == "c-groc"


async def test_sync_withdraws_a_suggestion_whose_evidence_is_gone():
    store = _store()
    store["counterparties"] = [{"id": "cp-x", "user_id": "A", "name": "SOMEONE",
                                "kind": "unknown", "role": "landlord",
                                "role_status": "suggested", "role_evidence": "old rule"}]
    store["counterparty_aliases"] = [{"user_id": "A", "counterparty_id": "cp-x",
                                      "alias_key": "SOMEONE", "raw_example": "SOMEONE"}]
    store["transactions"] = [{"id": "t", "user_id": "A", "date": "2026-04-20",
                              "amount": 700, "raw_merchant": "SOMEONE", "category_id": None}]
    db = _FakeDB(store)
    await api.sync(user_id="A", db=db)
    cp = db.store["counterparties"][0]
    assert (cp["role"], cp["role_status"]) == (None, None)


async def test_sync_never_withdraws_a_confirmed_role():
    store = _store()
    store["counterparties"] = [{"id": "cp-x", "user_id": "A", "name": "SOMEONE",
                                "kind": "unknown", "role": "landlord",
                                "role_status": "confirmed", "role_evidence": None}]
    store["counterparty_aliases"] = [{"user_id": "A", "counterparty_id": "cp-x",
                                      "alias_key": "SOMEONE", "raw_example": "SOMEONE"}]
    store["transactions"] = [{"id": "t", "user_id": "A", "date": "2026-04-20",
                              "amount": 700, "raw_merchant": "SOMEONE", "category_id": None}]
    db = _FakeDB(store)
    await api.sync(user_id="A", db=db)
    assert db.store["counterparties"][0]["role_status"] == "confirmed"
