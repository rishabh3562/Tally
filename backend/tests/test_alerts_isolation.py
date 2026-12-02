"""Two-user isolation + quietness guarantees for the alerts API."""

import pytest
from fastapi import HTTPException

from app.api import alerts as api
from tests.test_counterparties_isolation import _FakeDB


def _alert(i, user, **kw):
    return {"id": f"al-{i}", "user_id": user, "detector": "large_payment",
            "fingerprint": f"large_payment:{i}", "subject_key": f"PAYEE{i}",
            "severity": 60, "title": f"t{i}", "body": "b", "status": "open",
            "visible": True, **kw}


def _store():
    return {
        "alerts": [_alert(1, "A"), _alert(2, "B"), _alert(3, "A", visible=False)],
        "alert_suppressions": [],
        "categories": [], "transactions": [], "counterparties": [],
        "counterparty_aliases": [], "obligations": [],
    }


async def test_list_is_scoped_and_hides_low_ranked():
    db = _FakeDB(_store())
    out = await api.list_alerts(include_hidden=False, include_closed=False, user_id="A", db=db)
    assert [a["id"] for a in out["data"]] == ["al-1"]
    assert out["hidden_open"] == 1
    out = await api.list_alerts(include_hidden=True, include_closed=False, user_id="A", db=db)
    assert {a["id"] for a in out["data"]} == {"al-1", "al-3"}


async def test_cannot_dismiss_another_users_alert():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.update_alert("al-2", api.UpdateAlertRequest(status="dismissed", suppress=True),
                               user_id="A", db=db)
    assert e.value.status_code == 404
    assert db.store["alerts"][1]["status"] == "open"
    assert db.store["alert_suppressions"] == []


async def test_this_is_normal_suppresses_for_that_user_only():
    db = _FakeDB(_store())
    await api.update_alert("al-1", api.UpdateAlertRequest(status="dismissed", suppress=True),
                           user_id="A", db=db)
    assert db.store["alerts"][0]["status"] == "dismissed"
    sup = [(s["user_id"], s["detector"], s["subject_key"]) for s in db.store["alert_suppressions"]]
    assert sup == [("A", "large_payment", "PAYEE1")]


async def test_scan_never_reraises_and_respects_suppression(monkeypatch):
    from app.services import alerts as svc
    cands = [
        {"detector": "large_payment", "fingerprint": "large_payment:1", "subject_key": "PAYEE1",
         "severity": 90, "title": "already raised", "body": "", "amount": 1,
         "occurred_on": None, "transaction_ids": []},
        {"detector": "large_payment", "fingerprint": "large_payment:new", "subject_key": "MUTED",
         "severity": 90, "title": "suppressed", "body": "", "amount": 1,
         "occurred_on": None, "transaction_ids": []},
    ] + [
        {"detector": "possible_duplicate", "fingerprint": f"possible_duplicate:{n}",
         "subject_key": f"S{n}", "severity": 60 + n, "title": f"new {n}", "body": "",
         "amount": 1, "occurred_on": None, "transaction_ids": []}
        for n in range(5)
    ]
    monkeypatch.setattr(svc, "detect", lambda *a, **k: cands)
    store = _store()
    store["alert_suppressions"] = [{"user_id": "A", "detector": "large_payment",
                                    "subject_key": "MUTED"}]
    db = _FakeDB(store)
    out = await api.scan(user_id="A", db=db)
    assert out["new"] == 5 and out["suppressed"] == 1
    new = [a for a in db.store["alerts"] if a["user_id"] == "A" and a["title"].startswith("new")]
    # Only the top MAX_NEW_VISIBLE by severity are shown; the rest are stored hidden.
    assert sorted(a["title"] for a in new if a["visible"]) == ["new 2", "new 3", "new 4"]
    # A second scan adds nothing.
    again = await api.scan(user_id="A", db=db)
    assert again["new"] == 0


async def test_alert_closes_itself_when_its_evidence_disappears(monkeypatch):
    from app.services import alerts as svc
    store = _store()
    store["alerts"][0].update(fingerprint="rent_covered:2026-05", occurred_on="2026-05-03")
    store["transactions"] = [{"id": "x", "user_id": "A", "date": "2026-06-20", "amount": 10,
                              "raw_merchant": "TEA", "category_id": None}]
    monkeypatch.setattr(svc, "detect", lambda *a, **k: [])   # the repayment arrived
    db = _FakeDB(store)
    out = await api.scan(user_id="A", db=db)
    assert out["auto_resolved"] >= 1
    assert db.store["alerts"][0]["status"] == "resolved"
    assert db.store["alerts"][1]["status"] == "open"      # user B untouched
