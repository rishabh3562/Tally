"""Tools the chat agent can call to work on the user's financial data.

Each tool is a plain, deterministic function that queries the user's data through
PostgREST (never raw SQL) and returns compact, JSON-serialisable structured data —
NOT prose. The agent (``chat_agent.py``) decides which tool to call; the numbers it
answers with come only from these tools, so figures are always real.

Security: ``user_id`` is injected by the server on every call and is NEVER taken
from model output. The model only supplies the non-identifying ``args`` (dates,
keywords, limits), which are additionally validated/clamped here.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Any, Callable, Optional

from supabase import Client

from app.core.paging import fetch_all

from app.services.chat_service import (
    _category_name,
    _fetch_transactions,
    _period_label,
    _spend_only,
    data_coverage,
    parse_period,
)

logger = logging.getLogger("tally.chat.tools")

# Hard cap on rows we ever feed back to a (weak, small-context) model.
_MAX_ROWS = 15

# Write-action safety: a merchant token must be at least this specific, and a
# single bulk categorize may not silently touch more than this many DISTINCT
# merchants (a vague token like "pay" must not relabel half the history).
_MIN_MERCHANT_TOKEN = 4
_MAX_BULK_MERCHANTS = 10


def _clamp_limit(value: Any, default: int, hard_max: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, hard_max))


def _resolve_period(start: Optional[str], end: Optional[str], question: str) -> tuple[Optional[str], Optional[str]]:
    """Prefer explicit dates the model supplied; otherwise parse from the question."""
    if start or end:
        return start, end
    return parse_period(question)


def _empty_period_flag(
    db: Client, user_id: str, start: Optional[str], end: Optional[str], found: int
) -> dict[str, Any]:
    """Extra result keys telling the model a bounded period is genuinely empty.

    Without this a question about a month the user has no data for comes back as
    a truthful-but-useless "Rs 0". With it, the agent can (and `chat_agent` does)
    say the period is empty and name the range that isn't.
    """
    if found or not (start or end):
        return {}
    cov = data_coverage(db, user_id)
    return {
        "no_data_in_period": True,
        "data_covers": {"first": cov["first"], "last": cov["last"]},
        "period_start": start,
        "period_end": end,
    }


# --- tools ------------------------------------------------------------------

def get_spending_summary(
    db: Client, user_id: str, *, start: Optional[str] = None, end: Optional[str] = None,
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Totals (spent / received / net) and transaction count for a date range."""
    start, end = _resolve_period(start, end, question)
    txns = _fetch_transactions(db, user_id, start, end)
    total_spent = sum(float(t["amount"]) for t in _spend_only(txns))
    total_received = sum(-float(t["amount"]) for t in txns if float(t.get("amount") or 0) < 0)
    return {
        "period": _period_label(start, end),
        "total_spent": round(total_spent, 2),
        "total_received": round(total_received, 2),
        "net": round(total_received - total_spent, 2),
        "txn_count": len(txns),
        **_empty_period_flag(db, user_id, start, end, len(txns)),
    }


def get_spending_by_category(
    db: Client, user_id: str, *, start: Optional[str] = None, end: Optional[str] = None,
    category: Optional[str] = None, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Spending grouped by category for a date range (optionally one category)."""
    start, end = _resolve_period(start, end, question)
    spend = _spend_only(_fetch_transactions(db, user_id, start, end))
    totals: dict[str, dict[str, float]] = defaultdict(lambda: {"total": 0.0, "count": 0})
    for t in spend:
        name = _category_name(t)
        totals[name]["total"] += float(t["amount"])
        totals[name]["count"] += 1

    rows = sorted(
        ({"name": k, "total": round(v["total"], 2), "count": int(v["count"])}
         for k, v in totals.items()),
        key=lambda r: r["total"], reverse=True,
    )
    all_rows = rows
    if category:
        cl = category.lower()
        rows = [r for r in rows if cl in r["name"].lower()]
    out = {
        "period": _period_label(start, end),
        "categories": rows[:_MAX_ROWS],
        "total_spent": round(sum(r["total"] for r in rows), 2),
        **_empty_period_flag(db, user_id, start, end, len(spend)),
    }
    # The period has spending but NOT in the asked-for category: the second shape
    # of the Rs 0 problem. Hand the model what IS there so the answer can be
    # useful, and let chat_agent compose it rather than trusting a weak model to
    # interpret an empty list.
    if category and not rows and all_rows:
        out.update({
            "no_data_for_category": True,
            "category_requested": category,
            "period_start": start,
            "period_end": end,
            "categories_present": all_rows[:_MAX_ROWS],
            "uncategorized_total": next(
                (r["total"] for r in all_rows if r["name"] == "Other"), 0.0
            ),
        })
    return out


def get_top_merchants(
    db: Client, user_id: str, *, start: Optional[str] = None, end: Optional[str] = None,
    limit: int = 10, question: str = "", **_: Any,
) -> dict[str, Any]:
    """The biggest merchants by total spend for a date range."""
    start, end = _resolve_period(start, end, question)
    limit = _clamp_limit(limit, 10, _MAX_ROWS)
    from app.services.merchant import canonical_merchant
    spend = _spend_only(_fetch_transactions(db, user_id, start, end))
    totals: dict[str, dict[str, float]] = defaultdict(lambda: {"total": 0.0, "count": 0})
    for t in spend:
        m = canonical_merchant(t.get("raw_merchant") or "Unknown")
        totals[m]["total"] += float(t["amount"])
        totals[m]["count"] += 1
    rows = sorted(
        ({"name": k, "total": round(v["total"], 2), "count": int(v["count"])}
         for k, v in totals.items()),
        key=lambda r: r["total"], reverse=True,
    )
    return {
        "period": _period_label(start, end),
        "merchants": rows[:limit],
        **_empty_period_flag(db, user_id, start, end, len(spend)),
    }


def search_transactions(
    db: Client, user_id: str, *, keyword: str = "", start: Optional[str] = None,
    end: Optional[str] = None, limit: int = 10, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Find transactions whose merchant matches a keyword.

    Brand-aware: one brand is stored under many strings (DMart is
    ``AVENUESUPERMARTSLTD``, Swiggy is also ``BundlTechnologiespvtLtd``), so a
    literal LIKE on the keyword answers "Rs 0" for a merchant the user shops at
    weekly. When the keyword names a known brand we match on the canonical name
    instead — the same rule the deterministic answer already used.

    ``count`` and ``total_amount`` cover EVERY match; ``transactions`` is the most
    recent ``limit`` of them as a sample (a total computed over one capped page
    would be quietly wrong, and the model presents it as the total).
    """
    from app.services.merchant import BRAND_NAMES, canonical_merchant

    start, end = _resolve_period(start, end, question)
    limit = _clamp_limit(limit, 10, _MAX_ROWS)
    kw = (keyword or "").strip()
    if not kw:
        return {"keyword": kw, "count": 0, "transactions": [], "note": "no keyword provided"}

    canon = canonical_merchant(kw)
    brand = canon if canon in BRAND_NAMES else None

    def _scoped():
        q = (
            db.table("transactions")
            .select("date,amount,raw_merchant,counterparty,categories(name)")
            .eq("user_id", user_id)
        )
        if start:
            q = q.gte("date", start)
        if end:
            q = q.lte("date", end)
        return q

    if brand:
        rows = [
            r for r in fetch_all(_scoped())
            if canonical_merchant(r.get("raw_merchant") or "") == brand
            or kw.lower() in (r.get("raw_merchant") or "").lower()
        ]
    else:
        rows = fetch_all(_scoped().ilike("raw_merchant", f"%{kw}%"))

    rows.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
    out = [
        {
            "date": r.get("date"),
            "merchant": r.get("raw_merchant") or r.get("counterparty") or "Unknown",
            "amount": round(float(r.get("amount") or 0), 2),
            "category": _category_name(r),
        }
        for r in rows
    ]
    result: dict[str, Any] = {
        "keyword": kw,
        "count": len(out),
        "total_amount": round(sum(t["amount"] for t in out), 2),
        "transactions": out[:limit],
    }
    if brand:
        result["matched_brand"] = brand
    if len(out) > limit:
        result["note"] = (
            f"showing the {limit} most recent of {len(out)}; count and total_amount "
            "cover all of them"
        )
    return result


def list_events(db: Client, user_id: str, *, question: str = "", **_: Any) -> dict[str, Any]:
    """List the user's events (trips/occasions) with their totals."""
    rows = (
        db.table("events")
        .select("name,summary,total_amount")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(_MAX_ROWS)
        .execute()
        .data
        or []
    )
    events = [
        {
            "name": e.get("name", "Untitled"),
            "total_amount": round(float(e.get("total_amount") or 0), 2),
            "summary": e.get("summary"),
        }
        for e in rows
    ]
    return {"events": events}


def compare_periods(
    db: Client, user_id: str, *, period_a_start: Optional[str] = None,
    period_a_end: Optional[str] = None, period_b_start: Optional[str] = None,
    period_b_end: Optional[str] = None, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Compare spending totals between two date ranges in a single call."""
    a = get_spending_summary(db, user_id, start=period_a_start, end=period_a_end)
    b = get_spending_summary(db, user_id, start=period_b_start, end=period_b_end)
    out: dict[str, Any] = {
        "period_a": a,
        "period_b": b,
        "spent_difference": round(a["total_spent"] - b["total_spent"], 2),
    }
    # Both sides empty is not a comparison — hoist the flag to the top level so
    # `chat_agent` answers "that period has no data" instead of "Rs 0 in both".
    # (It only inspects the outermost result; nested flags would be invisible.)
    if a.get("no_data_in_period") and b.get("no_data_in_period"):
        starts = [x for x in (a["period_start"], b["period_start"]) if x]
        ends = [x for x in (a["period_end"], b["period_end"]) if x]
        out.update({
            "no_data_in_period": True,
            "data_covers": a["data_covers"],
            "period_start": min(starts) if starts else None,
            "period_end": max(ends) if ends else None,
        })
    return out


def get_largest_transactions(
    db: Client, user_id: str, *, start: Optional[str] = None, end: Optional[str] = None,
    limit: int = 5, question: str = "", **_: Any,
) -> dict[str, Any]:
    """The biggest individual spends (merchant, amount, date) for a date range —
    answers 'what was my biggest expense'."""
    from app.services.merchant import canonical_merchant
    start, end = _resolve_period(start, end, question)
    limit = _clamp_limit(limit, 5, _MAX_ROWS)
    spend = sorted(
        _spend_only(_fetch_transactions(db, user_id, start, end)),
        key=lambda t: float(t["amount"]), reverse=True,
    )[:limit]
    return {
        "period": _period_label(start, end),
        "transactions": [
            {
                "merchant": canonical_merchant(t.get("raw_merchant") or "Unknown"),
                "amount": round(float(t["amount"]), 2),
                "date": t.get("date"),
            }
            for t in spend
        ],
        **_empty_period_flag(db, user_id, start, end, len(spend)),
    }


# --- action tools (these MUTATE data) ---------------------------------------
# Kept in a separate registry from the read tools above. They reuse the exact
# same rules as the triage UI (assign every row of a merchant + remember it via
# learning_records), are user-scoped, reversible (they only set category_id),
# and always report precisely what changed so the agent can confirm it.

def _visible_categories(db: Client, user_id: str) -> list[dict[str, Any]]:
    return (
        db.table("categories").select("id,name")
        .or_(f"user_id.is.null,user_id.eq.{user_id}")
        .execute().data
        or []
    )


def categorize_merchant(
    db: Client, user_id: str, *, merchant: str = "", category: str = "",
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Set the category for EVERY payment whose merchant matches ``merchant``.

    Substring match on raw_merchant, applied to all of the user's matching rows,
    and remembered in ``learning_records`` for future imports. ``category`` must
    be an existing category name (create it first with ``create_category``).
    """
    merchant = (merchant or "").strip()
    category = (category or "").strip()
    if not merchant or not category:
        return {"error": "need both a merchant and a category"}
    if len(merchant) < _MIN_MERCHANT_TOKEN:
        return {
            "error": f"'{merchant}' is too short/ambiguous — give a more specific "
                     "merchant name so I don't relabel unrelated payments"
        }

    cats = _visible_categories(db, user_id)
    match = next((c for c in cats if c["name"].lower() == category.lower()), None)
    if not match:
        return {
            "error": f"no category named '{category}'",
            "available_categories": [c["name"] for c in cats],
        }

    rows = fetch_all(
        db.table("transactions").select("raw_merchant")
        .eq("user_id", user_id)
        .ilike("raw_merchant", f"%{merchant}%")
    )
    merchants = sorted({r["raw_merchant"] for r in rows if r.get("raw_merchant")})
    if not merchants:
        return {
            "action": "categorize_merchant", "merchant_query": merchant,
            "category": match["name"], "matched_merchants": [],
            "transactions_updated": 0, "note": "no matching merchant found",
        }
    # Too broad: don't silently relabel many unrelated merchants — hand it back
    # so the agent asks the user to be more specific.
    if len(merchants) > _MAX_BULK_MERCHANTS:
        return {
            "action": "categorize_merchant", "needs_confirmation": True,
            "merchant_query": merchant, "category": match["name"],
            "matched_merchants": merchants, "transactions_updated": 0,
        }

    updated = 0
    for m in merchants:
        upd = (
            db.table("transactions")
            .update({"category_id": match["id"], "confidence_score": 1.0})
            .eq("user_id", user_id).eq("raw_merchant", m).execute()
        )
        updated += len(upd.data or [])
        try:
            db.table("learning_records").upsert(
                # Told to us in words by the user, so it counts as their decision
                # and outranks the rule engine from here on.
                {"user_id": user_id, "raw_merchant": m,
                 "category_id": match["id"], "source": "user"},
                on_conflict="user_id,raw_merchant",
            ).execute()
        except Exception as e:
            logger.warning("categorize_merchant learning upsert failed for %s: %s", m, e)

    return {
        "action": "categorize_merchant", "merchant_query": merchant,
        "category": match["name"], "matched_merchants": merchants,
        "transactions_updated": updated,
    }


def create_category(
    db: Client, user_id: str, *, name: str = "", icon: str = "🏷️",
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Create a user-scoped custom category (e.g. 'Rent'). Idempotent by name."""
    name = (name or "").strip()
    if not name:
        return {"error": "category name is required"}
    existing = (
        db.table("categories").select("id,name")
        .or_(f"user_id.is.null,user_id.eq.{user_id}")
        .ilike("name", name).execute().data
        or []
    )
    if existing:
        return {"action": "create_category", "category": existing[0], "created": False}
    row = (
        db.table("categories")
        .insert({"name": name, "icon": icon or "🏷️", "user_id": user_id})
        .execute().data
    )
    return {"action": "create_category", "category": (row or [{}])[0], "created": True}


def rename_category(
    db: Client, user_id: str, *, old_name: str = "", new_name: str = "",
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Rename one of the user's OWN categories. Never a system category (user_id
    NULL) — those are shared across everyone, so renaming one is forbidden. Scoped
    to the caller's user_id (service-role bypasses RLS, so the .eq is the guard)."""
    old_name = (old_name or "").strip()
    new_name = (new_name or "").strip()
    if not old_name or not new_name:
        return {"error": "both the current and the new category name are required"}
    if old_name.lower() == new_name.lower():
        return {"error": f"“{old_name}” is already called that"}
    owned = (
        db.table("categories").select("id,name")
        .eq("user_id", user_id).ilike("name", old_name).execute().data
        or []
    )
    if not owned:
        visible = _visible_categories(db, user_id)
        if any(c["name"].lower() == old_name.lower() for c in visible):
            return {"error": f"“{old_name}” is a built-in category and can't be renamed"}
        return {"error": f"you don't have a category called “{old_name}”"}
    # Don't let a rename collide with another existing (own or system) name.
    if any(
        c["name"].lower() == new_name.lower() and c["id"] != owned[0]["id"]
        for c in _visible_categories(db, user_id)
    ):
        return {"error": f"a category called “{new_name}” already exists"}
    db.table("categories").update({"name": new_name}).eq(
        "id", owned[0]["id"]
    ).eq("user_id", user_id).execute()
    return {"action": "rename_category", "old_name": owned[0]["name"], "new_name": new_name}


def set_category_icon(
    db: Client, user_id: str, *, name: str = "", icon: str = "",
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Set the emoji icon on one of the user's OWN categories. System categories
    (user_id NULL) are shared, so their icon is left alone. Scoped to the caller."""
    name = (name or "").strip()
    icon = (icon or "").strip()
    if not name or not icon:
        return {"error": "a category name and an emoji are required"}
    # Guard against setting the icon to a plain word ("house") instead of an emoji.
    if icon.isascii() and icon.isalnum():
        return {"error": "give me an emoji for the icon, e.g. 🏠"}
    owned = (
        db.table("categories").select("id,name")
        .eq("user_id", user_id).ilike("name", name).execute().data
        or []
    )
    if not owned:
        if any(c["name"].lower() == name.lower() for c in _visible_categories(db, user_id)):
            return {"error": f"“{name}” is a built-in category and can't be changed"}
        return {"error": f"you don't have a category called “{name}”"}
    db.table("categories").update({"icon": icon}).eq(
        "id", owned[0]["id"]
    ).eq("user_id", user_id).execute()
    return {"action": "set_category_icon", "name": owned[0]["name"], "icon": icon}


def delete_category(
    db: Client, user_id: str, *, name: str = "", question: str = "", **_: Any,
) -> dict[str, Any]:
    """Delete one of the user's OWN categories — but ONLY if it's empty, so no
    label can ever be lost. Refuses built-in categories and any category that
    still has transactions. Scoped to the caller's user_id."""
    name = (name or "").strip()
    if not name:
        return {"error": "a category name is required"}
    owned = (
        db.table("categories").select("id,name")
        .eq("user_id", user_id).ilike("name", name).execute().data
        or []
    )
    if not owned:
        if any(c["name"].lower() == name.lower() for c in _visible_categories(db, user_id)):
            return {"error": f"“{name}” is a built-in category and can't be deleted"}
        return {"error": f"you don't have a category called “{name}”"}
    cat_id = owned[0]["id"]
    used = (
        db.table("transactions").select("id")
        .eq("user_id", user_id).eq("category_id", cat_id).limit(1).execute().data
        or []
    )
    if used:
        return {"error": f"“{owned[0]['name']}” still has transactions — recategorize them first"}
    db.table("categories").delete().eq("id", cat_id).eq("user_id", user_id).execute()
    return {"action": "delete_category", "name": owned[0]["name"]}


def merge_categories(
    db: Client, user_id: str, *, source: str = "", target: str = "",
    question: str = "", **_: Any,
) -> dict[str, Any]:
    """Move every transaction from the user's OWN `source` category into `target`,
    then delete the now-empty source. No transaction is lost — only the source
    LABEL is removed. The source must be user-owned (can't delete a built-in);
    the target can be any visible category. Scoped to the caller's user_id."""
    source = (source or "").strip()
    target = (target or "").strip()
    if not source or not target:
        return {"error": "tell me which category to merge and what to merge it into"}
    if source.lower() == target.lower():
        return {"error": f"“{source}” and “{target}” are the same category"}

    src = (
        db.table("categories").select("id,name")
        .eq("user_id", user_id).ilike("name", source).execute().data
        or []
    )
    visible = _visible_categories(db, user_id)
    if not src:
        if any(c["name"].lower() == source.lower() for c in visible):
            return {"error": f"“{source}” is a built-in category and can't be merged away"}
        return {"error": f"you don't have a category called “{source}”"}
    tgt = next((c for c in visible if c["name"].lower() == target.lower()), None)
    if not tgt:
        return {"error": f"there's no category called “{target}” to merge into"}

    src_id, tgt_id = src[0]["id"], tgt["id"]
    moved = (
        db.table("transactions").update({"category_id": tgt_id})
        .eq("user_id", user_id).eq("category_id", src_id).execute().data
        or []
    )
    db.table("categories").delete().eq("id", src_id).eq("user_id", user_id).execute()
    return {
        "action": "merge_categories",
        "source": src[0]["name"], "target": tgt["name"],
        "moved": len(moved),
    }


def get_recurring_payments(
    db: Client, user_id: str, *, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Read tool: merchants charged on a regular monthly cadence (subscriptions,
    rent, memberships) with their estimated monthly cost."""
    from app.services.recurring import detect_recurring

    rows = fetch_all(
        db.table("transactions").select("amount,date,raw_merchant")
        .eq("user_id", user_id).eq("is_transfer", False)
    )
    items = detect_recurring(rows)
    return {
        "recurring": items,
        "count": len(items),
        "monthly_total": round(sum(i["monthly"] for i in items), 2),
    }


def get_monthly_spending(
    db: Client, user_id: str, *, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Read tool: total spend for EVERY month, oldest first. Answers "what does my
    spending look like month by month" — which used to have no tool at all, so the
    model reached for the average instead."""
    from app.services.chat_service import monthly_spending

    rows = _fetch_transactions(db, user_id, None, None)
    months = monthly_spending(rows)
    return {
        "months": [{"month": ym, "spent": round(amt, 2)} for ym, amt in months],
        "count": len(months),
        "total_spent": round(sum(a for _, a in months), 2),
    }


def get_frequent_merchants(
    db: Client, user_id: str, *, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Read tool: the merchants paid most OFTEN (small, frequent spends that add
    up) — a different question from which merchant cost the most."""
    from app.services.habits import detect_habits

    rows = fetch_all(
        db.table("transactions").select("amount,date,raw_merchant")
        .eq("user_id", user_id).eq("is_transfer", False)
    )
    items = detect_habits(rows)
    return {
        "habits": items,
        "count": len(items),
        "combined_total": round(sum(i["total"] for i in items), 2),
    }


def get_category_movers(
    db: Client, user_id: str, *, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Read tool: categories whose spend rose/fell most between the two most
    recent months (biggest increase first)."""
    from app.services.movers import compute_category_movers

    rows = fetch_all(
        db.table("transactions").select("amount,date,categories(name)")
        .eq("user_id", user_id).eq("is_transfer", False)
    )
    return compute_category_movers(rows) or {"latest": None, "prev": None, "movers": []}


def get_average_monthly_spend(
    db: Client, user_id: str, *, question: str = "", **_: Any,
) -> dict[str, Any]:
    """Read tool: average spend per month across all history, plus the peak month."""
    from collections import defaultdict

    rows = fetch_all(
        db.table("transactions").select("amount,date")
        .eq("user_id", user_id).eq("is_transfer", False)
    )
    monthly: dict[str, float] = defaultdict(float)
    for r in rows:
        amt = float(r.get("amount") or 0)
        if amt <= 0:
            continue
        ym = str(r.get("date") or "")[:7]
        if len(ym) == 7:
            monthly[ym] += amt
    if not monthly:
        return {"average_monthly": 0.0, "months": 0}
    hi_month, hi_val = max(monthly.items(), key=lambda kv: kv[1])
    return {
        "average_monthly": round(sum(monthly.values()) / len(monthly), 2),
        "months": len(monthly),
        "peak_month": hi_month,
        "peak_amount": round(hi_val, 2),
    }


# --- ontology: who the money moves between ------------------------------------


def get_people(
    db: Client,
    user_id: str,
    *,
    name: Optional[str] = None,
    role: Optional[str] = None,
    two_way: Any = None,
    limit: Any = None,
    question: str = "",
    **_: Any,
) -> dict[str, Any]:
    """Counterparties (people, shops, landlord…) with what they are to the user
    and the money both ways. Filters: `name` (any spelling, substring) and/or
    `role`. A role is reported with its status — a *suggested* role is a guess the
    user hasn't confirmed and must be worded as one."""
    from app.services import ontology  # local: keeps chat_tools importable alone

    rows = ontology.graph_view(ontology.load_graph(db, user_id))
    if name:
        needle = re.sub(r"[^a-z0-9]", "", name.lower())
        rows = [
            r for r in rows
            if needle and any(
                needle in re.sub(r"[^a-z0-9]", "", s.lower())
                for s in [r["name"], *r["aliases"]]
            )
        ]
    if two_way in (True, "true", "True", 1, "1", "yes"):
        # A refund from a shop is not a relationship: people only.
        rows = [r for r in rows if r["out_total"] > 0 and r["in_total"] > 0
                and r["kind"] != "business"]
    if role:
        wanted = role.strip().lower().replace(" ", "_")
        rows = [r for r in rows if (r.get("role") or "") == wanted
                and r.get("role_status") != "dismissed"]
    n = _clamp_limit(limit, 10, 50)
    people = [
        {
            "name": r["name"],
            "role": r["role"] if r.get("role_status") != "dismissed" else None,
            "role_status": r.get("role_status"),
            "kind": r["kind"],
            "paid_to_them": round(r["out_total"], 2),
            "received_from_them": round(r["in_total"], 2),
            "net_paid": round(r["out_total"] - r["in_total"], 2),
            "payments": r["count"],
            "last_seen": r["last_seen"],
            "category": r["default_category"] or r["top_category"],
            "spellings": r["aliases"],
        }
        for r in rows[:n]
    ]
    return {"people": people, "matched": len(rows)}


def get_monthly_commitments(db: Client, user_id: str, *, question: str = "", **_: Any) -> dict[str, Any]:
    """Recurring monthly obligations (rent, subscriptions) from the ontology —
    confirmed ones and unconfirmed suggestions, kept separate."""
    rows = (
        db.table("obligations")
        .select("label,expected_amount,expected_day,status,evidence,counterparties(name)")
        .eq("user_id", user_id)
        .neq("status", "dismissed")
        .execute()
        .data
        or []
    )
    def _item(o: dict) -> dict:
        cp = o.get("counterparties") or {}
        return {
            "label": o["label"],
            "to": cp.get("name") if isinstance(cp, dict) else None,
            "amount": round(float(o["expected_amount"]), 2),
            "day_of_month": o.get("expected_day"),
            "evidence": o.get("evidence"),
        }
    confirmed = [_item(o) for o in rows if o["status"] == "confirmed"]
    suggested = [_item(o) for o in rows if o["status"] == "suggested"]
    return {
        "confirmed": confirmed,
        "confirmed_monthly_total": round(sum(c["amount"] for c in confirmed), 2),
        "suggested_unconfirmed": suggested,
    }


# --- registry & schema (fed to the model) -----------------------------------

def get_balances(db: Client, user_id: str, *, name: str = "", question: str = "", **_: Any) -> dict[str, Any]:
    """Read tool: recorded splits / settle-ups — who owes whom. Never inferred."""
    from app.services.ledger import balances

    out = balances(db, user_id)
    if name:
        n = re.sub(r"[^a-z0-9]", "", name.lower())
        out["people"] = [p for p in out["people"]
                         if n and n in re.sub(r"[^a-z0-9]", "", p["name"].lower())]
    for p in out["people"]:
        p["entries"] = [{"date": str(e["date"])[:10], "kind": e["kind"],
                         "amount": float(e["amount"]), "note": e.get("note")}
                        for e in p["entries"][:10]]
    out["recorded_people"] = len(out["people"])
    return out


def get_budget_status(db: Client, user_id: str, *, month: str = "", question: str = "", **_: Any) -> dict[str, Any]:
    """Read tool: the user's monthly budgets vs spend, for the latest month with
    data (or ``month`` as YYYY-MM). Coverage-aware: says how far the data goes."""
    from app.services.budgets import status

    try:
        out = status(db, user_id, month or None)
    except ValueError as e:
        return {"error": str(e)}
    return {
        "month": out["month"], "data_through": out["covered_through"],
        "month_complete": out["complete"],
        "budgets": [{k: b[k] for k in ("category", "monthly_limit", "spent", "remaining",
                                       "pct", "projected", "state", "typical")}
                    for b in out["budgets"]],
        "unbudgeted_typical": out.get("suggestions", []),
    }


TOOLS: dict[str, Callable[..., dict[str, Any]]] = {
    "get_spending_summary": get_spending_summary,
    "get_spending_by_category": get_spending_by_category,
    "get_top_merchants": get_top_merchants,
    "get_largest_transactions": get_largest_transactions,
    "search_transactions": search_transactions,
    "list_events": list_events,
    "compare_periods": compare_periods,
    "get_recurring_payments": get_recurring_payments,
    "get_frequent_merchants": get_frequent_merchants,
    "get_monthly_spending": get_monthly_spending,
    "get_category_movers": get_category_movers,
    "get_average_monthly_spend": get_average_monthly_spend,
    "get_people": get_people,
    "get_monthly_commitments": get_monthly_commitments,
    "get_balances": get_balances,
    "get_budget_status": get_budget_status,
}

# Mutating tools — separate registry so the read-only deterministic fallback and
# the figure-verification logic never treat them as data-fetch tools.
ACTION_TOOLS: dict[str, Callable[..., dict[str, Any]]] = {
    "categorize_merchant": categorize_merchant,
    "create_category": create_category,
    "rename_category": rename_category,
    "set_category_icon": set_category_icon,
    "delete_category": delete_category,
    "merge_categories": merge_categories,
}

# Human-readable schema injected into the selection prompt. Kept terse on purpose:
# weak free-tier models handle short, example-driven specs best.
TOOL_SPECS = """\
- get_spending_summary(start?, end?): totals spent/received/net and count for a date range.
- get_spending_by_category(start?, end?, category?): spending grouped by category; pass `category` to focus one.
- get_top_merchants(start?, end?, limit?): biggest merchants by spend for a date range.
- get_largest_transactions(start?, end?, limit?): the single biggest individual spends (biggest expense).
- search_transactions(keyword, start?, end?, limit?): find transactions whose merchant matches a keyword.
- list_events(): list the user's trips/events with totals.
- compare_periods(period_a_start, period_a_end, period_b_start, period_b_end): compare two date ranges.
- get_recurring_payments(): merchants charged on a regular monthly cadence (subscriptions, rent, memberships) + monthly total.
- get_frequent_merchants(): the merchants paid most OFTEN (frequency, not size) — small spends that add up.
- get_monthly_spending(): total spend for every month, oldest first (month-by-month shape, not an average).
- get_category_movers(): categories whose spend rose/fell the most between the two most recent months.
- get_average_monthly_spend(): average spend per month across all history + the peak month.
- get_people(name?, role?, two_way?, limit?): who the user pays or gets money from — one entry per real person/shop (all spellings merged) with role (landlord, flatmate, friend, regular_vendor…), paid_to_them, received_from_them, net_paid. Use for "how much have I paid my landlord", "who is X". Pass two_way=true for "who do I send money back and forth with" / "who owes me" / splits — it keeps only parties money flowed BOTH ways with; net_paid > 0 means the user paid them more. Net flow is NOT a record of debt (it may be splits, gifts or repayments): say "you've paid X Rs N more than they've paid you", never "X owes you" — for who owes whom use get_balances. A role with role_status "suggested" is unconfirmed: say "looks like", never state it as fact.
- get_monthly_commitments(): the user's recurring monthly obligations (rent etc.), confirmed total + unconfirmed suggestions.
- get_balances(name?): who owes whom, from splits and settle-ups the USER RECORDED — per person balance (> 0 they owe the user, < 0 the user owes them) with the entries, plus owed_to_you / you_owe totals. The ONLY source for "does X owe me" / "how much do I owe X". If a person has no entries, say nothing is recorded with them (they can record a split on People) — never infer debt from payments.
- get_budget_status(month?): budgets vs spend for the latest month WITH DATA (or month=YYYY-MM). state: over / on_pace_over / ok / partial (too few days of data to judge). Always say how far the data goes (data_through) when the month isn't complete — never call a partly-imported month "under budget". If budgets is empty, say none are set (they can add them on Budgets) and offer unbudgeted_typical as a starting point.
Dates are YYYY-MM-DD. Fields marked ? are optional; omit them if the user gave no range."""

# Action tools shown to the model only when the user asks to CHANGE something.
ACTION_SPECS = """\
- categorize_merchant(merchant, category): set the category for EVERY payment whose merchant matches `merchant` (substring) and remember it. `category` must be an existing category name.
- create_category(name): create a new custom category (e.g. 'Rent'). Use this first if the category the user wants does not exist, then call categorize_merchant.
- rename_category(old_name, new_name): rename one of the user's OWN custom categories. Cannot rename built-in categories.
- set_category_icon(name, icon): set the emoji icon on one of the user's OWN custom categories.
- delete_category(name): delete one of the user's OWN custom categories, only if it has no transactions.
- merge_categories(source, target): move every transaction from the user's OWN `source` category into `target`, then delete the empty source."""
