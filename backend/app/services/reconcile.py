"""One payment, two statements: combine them so upload ORDER never matters.

A UPI payment shows up in the payment app's statement (Google Pay: the payee's
name as you saw it, the exact time, which bank paid) AND in the bank statement
(the account the money really left, the bank's narration). Whichever file is
imported first, the stored row must end up the same:

    field                      taken from
    -------------------------  ----------------------------------------------
    payee / counterparty       app   (the name you recognise)
    date, time, funding        app   (when you paid; the bank may post a day late)
    account                    bank  (the statement OF that account is the authority)
    memo                       both  ("<app memo> || bank: <narration>")
    category                   a decision you made wins; else the app name's rule
    id, note, ledger, splits   untouched — the existing row is updated in place

Sources are recognised from the row itself, so no schema change is needed: the
GPay reader writes memos starting "Paid to | " / "Received from | ", a combined
row carries " || bank: ", anything else came from a bank statement.
"""

from __future__ import annotations

from typing import Any, Optional

APP, BANK, BOTH, MANUAL = "upi_app", "bank", "both", "manual"
BANK_MARK = " || bank: "


def source_of(row: dict[str, Any]) -> str:
    if row.get("source"):
        return row["source"]
    if row.get("is_manual"):
        return MANUAL
    memo = row.get("memo") or ""
    if BANK_MARK in memo:
        return BOTH
    if memo.startswith(("Paid to | ", "Received from | ")):
        return APP
    return BANK


def _iso(d: Any) -> Optional[str]:
    if d is None:
        return None
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def combine(existing: dict[str, Any], incoming: dict[str, Any],
            incoming_account: str) -> dict[str, Any]:
    """Field updates that turn ``existing`` into the combined row, or {} when
    there is nothing to combine (same kind of statement again, already combined,
    or a hand-added row). Pure."""
    ex_src, in_src = source_of(existing), source_of(incoming)
    if MANUAL in (ex_src, in_src) or ex_src == BOTH or ex_src == in_src or in_src == BOTH:
        return {}
    app, bank = (existing, incoming) if ex_src == APP else (incoming, existing)
    bank_account = existing.get("account_id") if ex_src == BANK else incoming_account
    bank_memo = (bank.get("memo") or "").strip()
    want = {
        "account_id": bank_account,
        "raw_merchant": app.get("raw_merchant"),
        "counterparty": app.get("counterparty") or app.get("raw_merchant"),
        "date": _iso(app.get("date")),
        "txn_time": app.get("txn_time"),
        "funding_source": app.get("funding_source"),
        "direction": app.get("direction") or existing.get("direction"),
        "memo": (app.get("memo") or "") + BANK_MARK + bank_memo,
    }
    return {k: v for k, v in want.items()
            if v is not None and (_iso(existing.get(k)) if k == "date" else existing.get(k)) != v}


def app_and_bank_names(existing: dict[str, Any], incoming: dict[str, Any]) -> tuple[str, str]:
    """(app spelling, bank spelling) of a pair ``combine`` accepted."""
    if source_of(existing) == APP:
        return existing.get("raw_merchant") or "", incoming.get("raw_merchant") or ""
    return incoming.get("raw_merchant") or "", existing.get("raw_merchant") or ""


def pick_category(existing: dict[str, Any], app_choice: tuple, bank_choice: tuple) -> Optional[tuple]:
    """(category_id, confidence) for a combined row, or None to keep what it has.

    Choices are (category_id, label, confidence) for the app's and the bank's
    spelling. Best first, the same whichever statement came first:
      1. a row the user filed by hand (confidence 1.0) keeps its category;
      2. a decision the user made for either spelling (app's first);
      3. a rule that actually matched — not "Other" (app's first, then bank's);
      4. "Other".
    """
    if float(existing.get("confidence_score") or 0) >= 1.0:
        return None
    for cat_id, _, conf in (app_choice, bank_choice):
        if cat_id and float(conf or 0) >= 1.0:
            return cat_id, 1.0
    for cat_id, label, conf in (app_choice, bank_choice):
        if cat_id and label and label != "Other":
            return cat_id, conf
    cat_id, _, conf = app_choice
    return (cat_id, conf) if cat_id else None
