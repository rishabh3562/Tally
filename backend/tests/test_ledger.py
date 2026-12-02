"""Who owes whom: only recorded facts, signs right, two users never mix."""

import datetime

import pytest
from fastapi import HTTPException

from app.api import ledger as api
from app.services import chat_tools
from tests.test_counterparties_isolation import _FakeDB


def _store():
    return {
        "counterparties": [{"id": "cp-p", "user_id": "A", "name": "PraveshRanjanTrivedi"},
                           {"id": "cp-b", "user_id": "B", "name": "BsFriend"}],
        "transactions": [
            {"id": "rent2", "user_id": "A", "date": "2026-05-03", "amount": 10500},
            {"id": "back", "user_id": "A", "date": "2026-05-12", "amount": -6000},
            {"id": "b-tx", "user_id": "B", "date": "2026-05-03", "amount": 500},
        ],
        "alerts": [{"id": "al-rent", "user_id": "A", "detector": "rent_covered",
                    "amount": 10500, "transaction_ids": ["rent2"], "status": "open"}],
        "ledger_entries": [],
    }


async def _bal(db, user="A"):
    return await api.get_balances(counterparty_id=None, user_id=user, db=db)


async def test_split_then_partial_repayment_leaves_the_right_balance():
    db = _FakeDB(_store())
    await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p",
                                     their_share=10500), user_id="A", db=db)
    await api.settle(api.SettleRequest(transaction_id="back", counterparty_id="cp-p"),
                     user_id="A", db=db)
    out = await _bal(db)
    assert out["people"][0]["balance"] == 4500 and out["owed_to_you"] == 4500
    assert out["you_owe"] == 0


async def test_they_paid_for_me_is_what_i_owe():
    db = _FakeDB(_store())
    await api.iou(api.IouRequest(counterparty_id="cp-p", direction="i_owe", amount=800,
                                 date=datetime.date(2026, 5, 20), note="electricity"),
                  user_id="A", db=db)
    out = await _bal(db)
    assert out["you_owe"] == 800 and out["people"][0]["balance"] == -800


async def test_same_payment_cannot_be_counted_twice_or_over_its_amount():
    db = _FakeDB(_store())
    req = api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p", their_share=5000)
    await api.split(req, user_id="A", db=db)
    with pytest.raises(HTTPException) as e:
        await api.split(req, user_id="A", db=db)
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        await api.split(api.SplitRequest(transaction_id="back", counterparty_id="cp-p",
                                         their_share=10), user_id="A", db=db)
    assert e.value.status_code == 400          # can't split money you received
    db2 = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p",
                                         their_share=20000), user_id="A", db=db2)
    assert e.value.status_code == 400


@pytest.mark.parametrize("tx,cp", [("b-tx", "cp-p"), ("rent2", "cp-b")])
async def test_cannot_use_another_users_payment_or_person(tx, cp):
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.split(api.SplitRequest(transaction_id=tx, counterparty_id=cp, their_share=1),
                        user_id="A", db=db)
    assert e.value.status_code == 404 and db.store["ledger_entries"] == []


async def test_balances_and_deletes_are_scoped():
    db = _FakeDB(_store())
    entry = await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p",
                                             their_share=100), user_id="A", db=db)
    assert (await _bal(db, "B"))["people"] == []
    with pytest.raises(HTTPException) as e:
        await api.delete(entry["id"], user_id="B", db=db)
    assert e.value.status_code == 404 and len(db.store["ledger_entries"]) == 1
    await api.delete(entry["id"], user_id="A", db=db)
    assert db.store["ledger_entries"] == []


async def test_rent_alert_becomes_a_recorded_split_and_closes():
    db = _FakeDB(_store())
    out = await api.from_rent_alert("al-rent", api.RentAlertSplitRequest(counterparty_id="cp-p"),
                                    user_id="A", db=db)
    assert out["status"] == "resolved" and db.store["alerts"][0]["status"] == "resolved"
    assert (await _bal(db))["owed_to_you"] == 10500
    with pytest.raises(HTTPException) as e:     # B can't act on A's alert
        await api.from_rent_alert("al-rent", api.RentAlertSplitRequest(counterparty_id="cp-b"),
                                  user_id="B", db=db)
    assert e.value.status_code == 404


async def test_chat_balance_tool_reports_only_recorded_entries():
    db = _FakeDB(_store())
    assert chat_tools.get_balances(db, "A", name="pravesh")["recorded_people"] == 0
    await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p",
                                     their_share=10500), user_id="A", db=db)
    out = chat_tools.get_balances(db, "A", name="pravesh")
    assert out["people"][0]["balance"] == 10500 and out["owed_to_you"] == 10500


async def test_merging_people_keeps_what_they_owe():
    from app.services.ontology import merge_counterparties
    store = _store()
    store["counterparties"].append({"id": "cp-p2", "user_id": "A", "name": "PRAVESH RANJAN"})
    store["counterparty_aliases"] = []
    db = _FakeDB(store)
    await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p",
                                     their_share=10500), user_id="A", db=db)
    # The repayment was recorded against the bank spelling, then the two are merged.
    await api.settle(api.SettleRequest(transaction_id="back", counterparty_id="cp-p2"),
                     user_id="A", db=db)
    # Same payment recorded against both: kept once after the merge.
    await api.split(api.SplitRequest(transaction_id="rent2", counterparty_id="cp-p2",
                                     their_share=10500), user_id="A", db=db)
    merge_counterparties(db, "A", "cp-p", "cp-p2")
    out = await _bal(db)
    assert [(p["counterparty_id"], p["balance"]) for p in out["people"]] == [("cp-p", 4500)]
