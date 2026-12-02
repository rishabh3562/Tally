"""Monthly budgets per category — judged against the data, not the calendar.

Statements arrive weeks or months late: "this month" by the wall clock usually
has no data at all, and a month the latest import only half covers isn't a
cheap month. So every figure here is tied to how far the data actually goes:

  * the default month is the latest month WITH data;
  * a partly covered month says so ("through 14 Jun") and is never "on track"
    merely because the rest of it hasn't been imported;
  * "on pace to overshoot" is only projected once >= PACE_MIN_DAYS are covered.

A budget on a parent category counts its sub-categories too. Spend = money out
(positive amounts), transfers excluded — the same convention as everywhere else.
"""

from __future__ import annotations

import calendar
import datetime
from collections import defaultdict
from statistics import median
from typing import Any, Iterable, Optional

from supabase import Client

from app.core.paging import fetch_all

PACE_MIN_DAYS = 20
PACE_OVER = 1.1          # projected >= 110% of the limit -> "on pace to overshoot"


def _d(v: Any) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def members(categories: list[dict], budget_cat_ids: Iterable[str]) -> dict[str, set[str]]:
    """Budget category -> itself + every descendant category id."""
    children: dict[str, list[str]] = defaultdict(list)
    for c in categories:
        if c.get("parent_id"):
            children[c["parent_id"]].append(c["id"])
    out = {}
    for root in budget_cat_ids:
        seen, stack = set(), [root]
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            stack.extend(children.get(cid, []))
        out[root] = seen
    return out


def evaluate(
    txns: list[dict],
    budgets: list[dict],
    member_map: dict[str, set[str]],
    month: Optional[tuple[int, int]] = None,
    shares: Optional[dict[str, float]] = None,
) -> dict[str, Any]:
    """Pure: budget status for one month. ``txns`` need date, amount, category_id
    (and id, to apply ``shares``: transaction id -> the part a person owes you
    back, recorded as a split — a budget counts YOUR share, not the gross)."""
    shares = shares or {}
    split_off: dict[tuple[int, int], dict[str, float]] = defaultdict(lambda: defaultdict(float))
    rows = []
    for t in txns:
        d = _d(t.get("date"))
        if d is None:
            continue
        amt = float(t.get("amount") or 0)
        owed_back = min(shares.get(t.get("id") or "", 0.0), amt) if amt > 0 else 0.0
        if owed_back and t.get("category_id"):
            split_off[(d.year, d.month)][t["category_id"]] += owed_back
        rows.append((d, amt - owed_back, t.get("category_id")))
    if not rows:
        return {"month": None, "covered_through": None, "complete": False,
                "months_available": [], "budgets": []}
    data_end = max(d for d, _, _ in rows)
    months = sorted({(d.year, d.month) for d, _, _ in rows})
    ym = month or (data_end.year, data_end.month)
    days_in = calendar.monthrange(*ym)[1]
    if (data_end.year, data_end.month) == ym:
        covered = data_end.day
    elif (data_end.year, data_end.month) > ym:
        covered = days_in
    else:
        covered = 0
    complete = covered >= days_in

    spent_by: dict[tuple[int, int], dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for d, amt, cid in rows:
        if amt > 0 and cid:
            spent_by[(d.year, d.month)][cid] += amt

    def spend(m: tuple[int, int], root: str) -> float:
        return round(sum(spent_by[m].get(c, 0.0) for c in member_map.get(root, {root})), 2)

    out = []
    prior_complete = [m for m in months if m < ym and (m < (data_end.year, data_end.month))][-3:]
    for b in budgets:
        root, limit = b["category_id"], float(b["monthly_limit"])
        spent = spend(ym, root)
        projected = None
        if not complete and covered >= PACE_MIN_DAYS:
            projected = round(spent / covered * days_in, 2)
        if spent > limit:
            state = "over"
        elif projected is not None and projected >= PACE_OVER * limit:
            state = "on_pace_over"
        elif not complete and covered < PACE_MIN_DAYS:
            state = "partial"
        else:
            state = "ok"
        typical = (round(median([spend(m, root) for m in prior_complete]), 2)
                   if prior_complete else None)
        shared = round(sum(split_off[ym].get(c, 0.0) for c in member_map.get(root, {root})), 2)
        out.append({
            "category_id": root, "monthly_limit": limit, "spent": spent,
            "split_off": shared,
            "remaining": round(limit - spent, 2), "pct": round(100 * spent / limit, 1),
            "projected": projected, "state": state, "typical": typical,
        })
    order = {"over": 0, "on_pace_over": 1, "ok": 2, "partial": 3}
    out.sort(key=lambda r: (order[r["state"]], -r["pct"]))
    return {
        "month": f"{ym[0]}-{ym[1]:02d}",
        "covered_through": (datetime.date(*ym, covered).isoformat() if covered else None),
        "complete": complete,
        "months_available": [f"{y}-{m:02d}" for y, m in months],
        "budgets": out,
    }


# --------------------------------------------------------------------------- DB


def _categories(db: Client, user_id: str) -> list[dict]:
    return db.table("categories").select("id,name,parent_id").or_(
        f"user_id.is.null,user_id.eq.{user_id}").execute().data or []


def load(db: Client, user_id: str) -> tuple[list[dict], list[dict], dict[str, set[str]], dict[str, str]]:
    cats = _categories(db, user_id)
    budgets = fetch_all(db.table("budgets").select("category_id,monthly_limit").eq("user_id", user_id))
    txns = fetch_all(db.table("transactions").select("id,date,amount,category_id")
                     .eq("user_id", user_id).eq("is_transfer", False))
    return txns, budgets, members(cats, [b["category_id"] for b in budgets]), \
        {c["id"]: c["name"] for c in cats}


def split_shares(db: Client, user_id: str) -> dict[str, float]:
    """Transaction id -> what people owe you back on it (recorded splits)."""
    out: dict[str, float] = defaultdict(float)
    try:
        for e in fetch_all(db.table("ledger_entries").select("transaction_id,amount,kind")
                           .eq("user_id", user_id).eq("kind", "split")):
            if e.get("transaction_id") and float(e["amount"]) > 0:
                out[e["transaction_id"]] += float(e["amount"])
    except Exception:          # a DB without migration 011
        return {}
    return dict(out)


def status(db: Client, user_id: str, month: Optional[str] = None) -> dict[str, Any]:
    txns, budgets, member_map, names = load(db, user_id)
    ym = None
    if month:
        try:
            y, m = month.split("-")
            ym = (int(y), int(m))
            calendar.monthrange(*ym)
        except (ValueError, calendar.IllegalMonthError):
            raise ValueError("month must look like 2026-06")
    out = evaluate(txns, budgets, member_map, ym, split_shares(db, user_id))
    for b in out["budgets"]:
        b["category"] = names.get(b["category_id"], "Unknown")
    out["suggestions"] = suggestions(txns, {b["category_id"] for b in budgets}, names)
    return out


def suggestions(txns: list[dict], budgeted: set[str], names: dict[str, str],
                limit: int = 6) -> list[dict]:
    """Unbudgeted categories with their typical month (median of the last three
    COMPLETE months), biggest first — what a sensible limit starts from."""
    rows = [(d, float(t.get("amount") or 0), t.get("category_id"))
            for t in txns if (d := _d(t.get("date"))) is not None]
    if not rows:
        return []
    end = max(d for d, _, _ in rows)
    last_full = (end.year, end.month) if end.day == calendar.monthrange(end.year, end.month)[1]         else (end.year, end.month - 1) if end.month > 1 else (end.year - 1, 12)
    months = sorted({(d.year, d.month) for d, _, _ in rows if (d.year, d.month) <= last_full})[-3:]
    if not months:
        return []
    per: dict[str, dict[tuple[int, int], float]] = defaultdict(lambda: defaultdict(float))
    for d, amt, cid in rows:
        if amt > 0 and cid and cid not in budgeted and (d.year, d.month) in months:
            per[cid][(d.year, d.month)] += amt
    out = [{"category_id": cid, "category": names.get(cid, "Unknown"),
            "typical": round(median([m.get(x, 0.0) for x in months]), 2)}
           for cid, m in per.items()]
    out = [o for o in out if o["typical"] > 0 and o["category"] not in ("Other", "Transfers")]
    return sorted(out, key=lambda o: -o["typical"])[:limit]


def set_budget(db: Client, user_id: str, category_id: str, monthly_limit: float) -> dict:
    ok = db.table("categories").select("id").eq("id", category_id).or_(
        f"user_id.is.null,user_id.eq.{user_id}").limit(1).execute().data
    if not ok:
        raise LookupError("category not found")
    if monthly_limit <= 0:
        raise ValueError("a budget must be more than zero")
    row = {"user_id": user_id, "category_id": category_id,
           "monthly_limit": round(monthly_limit, 2),
           "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    db.table("budgets").upsert(row, on_conflict="user_id,category_id").execute()
    return row


def delete_budget(db: Client, user_id: str, category_id: str) -> None:
    rows = db.table("budgets").select("id").eq("user_id", user_id).eq(
        "category_id", category_id).limit(1).execute().data
    if not rows:
        raise LookupError("budget not found")
    db.table("budgets").delete().eq("user_id", user_id).eq("category_id", category_id).execute()
