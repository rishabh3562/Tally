"""Hand-added payments: two-user isolation, and statement rows stay factual."""

import datetime

import pytest
from fastapi import HTTPException

from app.api import transactions as api
from app.schemas.transactions import ManualTransactionCreate, TransactionPatch, CategoryPatchRequest
from tests.test_counterparties_isolation import _FakeDB


def _store():
    return {
        "categories": [{"id": "c-rent", "name": "Rent", "user_id": None},
                       {"id": "c-b", "name": "B private", "user_id": "B"}],
        "accounts": [{"id": "acc-a", "user_id": "A"}, {"id": "acc-b", "user_id": "B"}],
        "counterparties": [{"id": "cp-p", "user_id": "A", "name": "PraveshRanjanTrivedi"},
                           {"id": "cp-l", "user_id": "A", "name": "SATHISH",
                            "default_category_id": "c-rent"},
                           {"id": "cp-b", "user_id": "B", "name": "SomeoneOfB"}],
        "transactions": [
            {"id": "stmt", "user_id": "A", "date": "2026-05-03", "amount": 10500,
             "raw_merchant": "SATHISH", "is_manual": False},
            {"id": "b-row", "user_id": "B", "date": "2026-05-03", "amount": 99,
             "raw_merchant": "X", "is_manual": True},
        ],
        "learning_records": [],
    }


def _create(**kw):
    base = dict(date=datetime.date(2026, 6, 3), amount=10500, description="Rent cash")
    return ManualTransactionCreate(**{**base, **kw})


async def test_cash_repayment_is_filed_under_the_known_person():
    db = _FakeDB(_store())
    out = await api.create_manual_transaction(
        _create(direction="in", description="Pravesh", counterparty_id="cp-p"),
        user_id="A", db=db)
    row = out["data"]
    assert row["amount"] == -10500 and row["raw_merchant"] == "PraveshRanjanTrivedi"
    assert row["is_manual"] is True and row["user_id"] == "A"


async def test_two_identical_cash_entries_are_two_rows():
    db = _FakeDB(_store())
    a = (await api.create_manual_transaction(_create(), user_id="A", db=db))["data"]
    b = (await api.create_manual_transaction(_create(), user_id="A", db=db))["data"]
    assert a["fingerprint"] != b["fingerprint"]


@pytest.mark.parametrize("kw", [{"counterparty_id": "cp-b"}, {"account_id": "acc-b"},
                                {"category_id": "c-b"}])
async def test_cannot_use_another_users_person_account_or_category(kw):
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.create_manual_transaction(_create(**kw), user_id="A", db=db)
    assert e.value.status_code == 404
    assert len(db.store["transactions"]) == 2


async def test_statement_rows_take_notes_but_not_rewrites():
    db = _FakeDB(_store())
    await api.edit_transaction("stmt", TransactionPatch(note="half was Pravesh's"),
                               user_id="A", db=db)
    assert db.store["transactions"][0]["note"] == "half was Pravesh's"
    with pytest.raises(HTTPException) as e:
        await api.edit_transaction("stmt", TransactionPatch(amount=1), user_id="A", db=db)
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        await api.delete_manual_transaction("stmt", user_id="A", db=db)
    assert e.value.status_code == 400 and len(db.store["transactions"]) == 2


async def test_manual_rows_can_be_corrected_and_deleted_by_their_owner_only():
    db = _FakeDB(_store())
    row = (await api.create_manual_transaction(_create(), user_id="A", db=db))["data"]
    await api.edit_transaction(row["id"], TransactionPatch(amount=10000), user_id="A", db=db)
    assert next(t for t in db.store["transactions"] if t["id"] == row["id"])["amount"] == 10000
    for call in (api.edit_transaction(row["id"], TransactionPatch(note="x"), user_id="B", db=db),
                 api.delete_manual_transaction(row["id"], user_id="B", db=db),
                 api.delete_manual_transaction("b-row", user_id="A", db=db)):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 404
    await api.delete_manual_transaction(row["id"], user_id="A", db=db)
    assert all(t["id"] != row["id"] for t in db.store["transactions"])


async def test_recategorising_into_another_users_private_category_is_refused():
    db = _FakeDB(_store())
    with pytest.raises(HTTPException) as e:
        await api.update_transaction_category("stmt", CategoryPatchRequest(category_id="c-b"),
                                              user_id="A", db=db)
    assert e.value.status_code == 404
    assert "category_id" not in db.store["transactions"][0]


async def test_cash_to_a_filed_person_takes_their_category():
    db = _FakeDB(_store())
    row = (await api.create_manual_transaction(_create(counterparty_id="cp-l"),
                                               user_id="A", db=db))["data"]
    assert row["category_id"] == "c-rent" and row["raw_merchant"] == "SATHISH"
