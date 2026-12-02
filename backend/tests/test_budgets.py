"""Budgets are judged against how far the data goes, not the calendar."""

import pytest
from fastapi import HTTPException

from app.api import budgets as api
from app.services.alerts import budget_alerts
from app.services.budgets import evaluate, members
from tests.test_counterparties_isolation import _FakeDB

CATS = [{"id": "food", "name": "Food", "parent_id": None},
        {"id": "pizza", "name": "Pizza", "parent_id": "food"},
        {"id": "travel", "name": "Travel", "parent_id": None}]
FOOD = [{"category_id": "food", "monthly_limit": 6000}]


def _tx(date, amount, cat="food"):
    return {"date": date, "amount": amount, "category_id": cat}


def _eval(txns, month=None, budgets=FOOD):
    return evaluate(txns, budgets, members(CATS, [b["category_id"] for b in budgets]), month)


def test_default_month_is_the_latest_with_data_and_subcategories_count():
    txns = [_tx("2026-05-10", 2000), _tx("2026-06-02", 1000), _tx("2026-06-25", 500, "pizza")]
    out = _eval(txns)
    assert out["month"] == "2026-06" and out["budgets"][0]["spent"] == 1500
    assert out["covered_through"] == "2026-06-25" and out["complete"] is False


def test_a_barely_covered_month_is_partial_not_fine():
    out = _eval([_tx("2026-05-31", 100), _tx("2026-06-05", 900)])
    b = out["budgets"][0]
    assert b["state"] == "partial" and b["projected"] is None


def test_pace_is_projected_only_with_enough_days():
    out = _eval([_tx("2026-05-31", 100)] + [_tx(f"2026-06-{d:02d}", 250) for d in range(1, 22)])
    b = out["budgets"][0]
    assert b["state"] == "on_pace_over" and b["projected"] > 6000 and b["spent"] < 6000


def test_over_is_over_even_in_a_partial_month():
    out = _eval([_tx("2026-06-03", 7000)])
    assert out["budgets"][0]["state"] == "over"


def test_complete_past_month_and_typical():
    txns = [_tx(f"2026-0{m}-15", 4000 + 1000 * (m - 3)) for m in (3, 4, 5)] + \
           [_tx("2026-06-30", 10)]
    out = _eval(txns, (2026, 5))
    b = out["budgets"][0]
    assert out["complete"] and b["state"] == "ok" and b["typical"] == 4500


def test_budget_alerts_say_how_far_the_data_goes():
    ev = _eval([_tx("2026-06-03", 7000)])
    a = budget_alerts([ev], {"food": "Food"})
    assert len(a) == 1 and a[0]["detector"] == "budget_over"
    assert "data only through 03 Jun" in a[0]["body"]


# ---------------------------------------------------------------- API isolation


def _store():
    return {
        "categories": [{"id": "food", "name": "Food", "user_id": None, "parent_id": None},
                       {"id": "b-cat", "name": "B's", "user_id": "B", "parent_id": None}],
        "budgets": [{"id": "bb", "user_id": "B", "category_id": "food", "monthly_limit": 1}],
        "transactions": [
            {"id": "t1", "user_id": "A", "date": "2026-06-03", "amount": 500,
             "category_id": "food", "is_transfer": False},
            {"id": "t2", "user_id": "B", "date": "2026-06-03", "amount": 99999,
             "category_id": "food", "is_transfer": False},
        ],
    }


async def test_budgets_are_per_user():
    db = _FakeDB(_store())
    await api.put_budget(api.BudgetRequest(category_id="food", monthly_limit=6000),
                         user_id="A", db=db)
    out = await api.get_budgets(month=None, user_id="A", db=db)
    assert [(b["monthly_limit"], b["spent"]) for b in out["budgets"]] == [(6000, 500)]
    with pytest.raises(HTTPException) as e:
        await api.put_budget(api.BudgetRequest(category_id="b-cat", monthly_limit=1),
                             user_id="A", db=db)
    assert e.value.status_code == 404
    await api.delete_budget("food", user_id="A", db=db)
    assert [b["user_id"] for b in db.store["budgets"]] == ["B"]


async def test_bad_month_is_a_400():
    with pytest.raises(HTTPException) as e:
        await api.get_budgets(month="June", user_id="A", db=_FakeDB(_store()))
    assert e.value.status_code == 400


def test_budget_questions_reach_the_agent():
    from app.services.chat_service import prefers_deterministic
    assert prefers_deterministic("am I over budget on food") is False
    assert prefers_deterministic("how is my budget this month") is False


async def test_chat_budget_tool_is_scoped_and_coverage_aware():
    from app.services import chat_tools
    db = _FakeDB(_store())
    await api.put_budget(api.BudgetRequest(category_id="food", monthly_limit=6000),
                         user_id="A", db=db)
    out = chat_tools.get_budget_status(db, "A")
    assert out["data_through"] == "2026-06-03" and out["month_complete"] is False
    assert out["budgets"][0]["spent"] == 500 and out["budgets"][0]["state"] == "partial"


def test_a_split_counts_only_your_share():
    txns = [{"id": "g", "date": "2026-06-03", "amount": 8000, "category_id": "food"}]
    out = evaluate(txns, FOOD, members(CATS, ["food"]), None, {"g": 4000})
    b = out["budgets"][0]
    assert b["spent"] == 4000 and b["split_off"] == 4000 and b["state"] != "over"
