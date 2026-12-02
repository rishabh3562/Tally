"""Who owes whom — from what the user RECORDED, never inferred.

Net money flow with a person is not debt (it's splits, gifts, repayments, all
mixed). So a balance here only ever comes from entries the user made:

  * split       you paid for something shared; ``their_share`` is owed to you
                (+), or they paid and you owe your share (-)
  * settlement  money moving between you two to square up; the entry is the
                transaction's own signed amount (they paid you back: -, you
                paid them back: +)

Balance = SUM(amount): > 0 they owe you, < 0 you owe them. Every read and
write is scoped by ``user_id``: the service-role key bypasses RLS.
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from typing import Any, Optional

from supabase import Client

from app.core.paging import fetch_all


def _owned(db: Client, table: str, user_id: str, row_id: str, cols: str = "*") -> dict:
    rows = db.table(table).select(cols).eq("id", row_id).eq("user_id", user_id).limit(1).execute().data
    if not rows:
        raise LookupError(f"{table.rstrip('s').replace('_', ' ')} not found")
    return rows[0]


def _insert(db: Client, row: dict) -> dict:
    if row.get("transaction_id"):
        dup = db.table("ledger_entries").select("id").eq("user_id", row["user_id"]).eq(
            "transaction_id", row["transaction_id"]).eq(
            "counterparty_id", row["counterparty_id"]).limit(1).execute().data
        if dup:
            raise ValueError("this payment is already recorded against this person")
    return (db.table("ledger_entries").insert(row).execute().data or [row])[0]


def record_split(db: Client, user_id: str, *, transaction_id: str, counterparty_id: str,
                 their_share: float, note: Optional[str] = None) -> dict:
    """You paid ``transaction_id``; ``counterparty_id`` owes you ``their_share``."""
    tx = _owned(db, "transactions", user_id, transaction_id, "id,amount,date")
    _owned(db, "counterparties", user_id, counterparty_id, "id")
    paid = float(tx["amount"])
    if paid <= 0:
        raise ValueError("a split is on money you paid; for money you received, record a settlement")
    if not 0 < their_share <= paid:
        raise ValueError(f"their share must be between 0 and the payment (₹{paid:,.0f})")
    return _insert(db, {
        "user_id": user_id, "counterparty_id": counterparty_id, "kind": "split",
        "amount": round(their_share, 2), "transaction_id": transaction_id,
        "date": str(tx["date"])[:10], "note": note,
    })


def record_settlement(db: Client, user_id: str, *, transaction_id: str, counterparty_id: str,
                      note: Optional[str] = None) -> dict:
    """``transaction_id`` was money between you and them, squaring up."""
    tx = _owned(db, "transactions", user_id, transaction_id, "id,amount,date")
    _owned(db, "counterparties", user_id, counterparty_id, "id")
    return _insert(db, {
        "user_id": user_id, "counterparty_id": counterparty_id, "kind": "settlement",
        "amount": round(float(tx["amount"]), 2), "transaction_id": transaction_id,
        "date": str(tx["date"])[:10], "note": note,
    })


def record_iou(db: Client, user_id: str, *, counterparty_id: str, direction: str,
               amount: float, date: datetime.date, note: Optional[str] = None) -> dict:
    """A shared cost with no transaction in your data ("Pravesh paid the
    electricity, my half is 800"). ``direction``: 'they_owe' or 'i_owe'."""
    _owned(db, "counterparties", user_id, counterparty_id, "id")
    if amount <= 0:
        raise ValueError("amount must be positive")
    signed = amount if direction == "they_owe" else -amount
    return _insert(db, {
        "user_id": user_id, "counterparty_id": counterparty_id, "kind": "split",
        "amount": round(signed, 2), "transaction_id": None,
        "date": date.isoformat(), "note": note,
    })


def delete_entry(db: Client, user_id: str, entry_id: str) -> None:
    _owned(db, "ledger_entries", user_id, entry_id, "id")
    db.table("ledger_entries").delete().eq("id", entry_id).eq("user_id", user_id).execute()


def balances(db: Client, user_id: str, counterparty_id: Optional[str] = None) -> dict[str, Any]:
    """Per-person balances with their entries, plus the two headline totals."""
    q = db.table("ledger_entries").select("*").eq("user_id", user_id)
    if counterparty_id:
        q = q.eq("counterparty_id", counterparty_id)
    entries = fetch_all(q)
    names = {c["id"]: c["name"] for c in fetch_all(
        db.table("counterparties").select("id,name").eq("user_id", user_id))}
    by: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        by[e["counterparty_id"]].append(e)
    people = []
    for cp_id, es in by.items():
        bal = round(sum(float(e["amount"]) for e in es), 2)
        people.append({
            "counterparty_id": cp_id, "name": names.get(cp_id, "Unknown"),
            "balance": bal,
            "entries": sorted(es, key=lambda e: (str(e["date"]), str(e.get("created_at") or "")),
                              reverse=True),
        })
    people.sort(key=lambda p: -abs(p["balance"]))
    return {
        "people": people,
        "owed_to_you": round(sum(p["balance"] for p in people if p["balance"] > 0), 2),
        "you_owe": round(-sum(p["balance"] for p in people if p["balance"] < 0), 2),
    }


def ledger_transaction_ids(db: Client, user_id: str) -> set[str]:
    """Transactions the user has already accounted for in the ledger."""
    return {e["transaction_id"] for e in fetch_all(
        db.table("ledger_entries").select("transaction_id").eq("user_id", user_id))
        if e.get("transaction_id")}


def record_rent_alert_as_split(db: Client, user_id: str, alert_id: str,
                               counterparty_id: str) -> dict:
    """Turn "you covered ₹X of rent" into a recorded fact: the extra is owed by
    the flatmate, booked against the month's rent payments, and the alert closes."""
    alert = _owned(db, "alerts", user_id, alert_id, "id,detector,amount,transaction_ids,status")
    if alert["detector"] != "rent_covered":
        raise ValueError("only a rent alert can be recorded as a split")
    remaining = float(alert.get("amount") or 0)
    made = []
    for tx_id in reversed(alert.get("transaction_ids") or []):
        if remaining <= 0:
            break
        tx = _owned(db, "transactions", user_id, tx_id, "id,amount")
        share = min(remaining, float(tx["amount"]))
        made.append(record_split(db, user_id, transaction_id=tx_id,
                                 counterparty_id=counterparty_id, their_share=share,
                                 note="Their share of rent"))
        remaining -= share
    db.table("alerts").update({
        "status": "resolved",
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }).eq("id", alert_id).eq("user_id", user_id).execute()
    return {"entries": made, "alert_id": alert_id, "status": "resolved"}
