"""Alerts: abnormalities worth a human's attention — and only those.

The user's brief: "raise abnormality cases so I can read them, but I don't want to
read hell". So the design is quiet first:

  * Detectors are DETERMINISTIC. They find the case and write the evidence in
    plain words from real figures; nothing is guessed, so nothing is invented.
  * Only a recent window is scanned (``WINDOW_DAYS`` before the newest
    transaction), so uploading six months of history doesn't raise six months of
    alerts.
  * Every alert has a stable fingerprint: a rescan never raises it again, and a
    dismissed alert stays dismissed.
  * At most ``MAX_NEW_VISIBLE`` new alerts per scan are shown, highest severity
    first; the rest are stored hidden.
  * "This is normal" suppresses that detector for that payee/category for good.

Pure detection (``detect``) is DB-free and unit-tested; ``scan_alerts`` is the DB
side, always scoped by ``user_id``.
"""

from __future__ import annotations

import datetime
import logging
from collections import defaultdict
from statistics import median
from typing import Any, Optional

from supabase import Client

from app.core.paging import fetch_all
from app.services.ontology import _inr, counterparty_key, load_graph

logger = logging.getLogger("tally.alerts")

WINDOW_DAYS = 60
MAX_NEW_VISIBLE = 3
MIN_VISIBLE_SEVERITY = 50

LARGE_MIN_AMOUNT = 3000
LARGE_BASELINE_MULTIPLE = 5
DUPLICATE_MIN_AMOUNT = 200
DUPLICATE_MAX_GAP_DAYS = 2
NEW_PAYEE_MIN_AMOUNT = 5000
SPIKE_RATIO = 1.75
SPIKE_MIN_DELTA = 3000
RENT_COVERED_RATIO = 1.4          # paid >= 1.4x your share -> you covered someone
REPAID_FRACTION = 0.8             # repayments >= 80% of the extra -> settled
REPAYMENT_LOOKAHEAD_DAYS = 45
MISSED_GRACE_DAYS = 7

# Categories a spike alert would only be noise for.
_SPIKE_IGNORED = {"Other", "Transfers", "Rent"}


def _d(value: Any) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _month_name(ym: tuple[int, int]) -> str:
    return datetime.date(ym[0], ym[1], 1).strftime("%b %Y")


def _alert(detector: str, fingerprint: str, subject: str, severity: float, title: str,
           body: str, amount: Optional[float], on: Optional[datetime.date],
           tx_ids: list[str]) -> dict:
    return {
        "detector": detector,
        "fingerprint": f"{detector}:{fingerprint}",
        "subject_key": subject,
        "severity": int(max(0, min(100, round(severity)))),
        "title": title,
        "body": body,
        "amount": round(amount, 2) if amount is not None else None,
        "occurred_on": on.isoformat() if on else None,
        "transaction_ids": [t for t in tx_ids if t],
    }


def detect(
    txns: list[dict],
    *,
    category_names: dict[str, str],
    parties: dict[str, dict],
    obligations: list[dict],
    window_days: int = WINDOW_DAYS,
    ledger_tx_ids: frozenset[str] | set[str] = frozenset(),
) -> list[dict]:
    """All alert candidates for the recent window.

    ``txns``: rows with id, date, amount (positive = out), raw_merchant, category_id.
    ``parties``: counterparty key -> {id, name, role, role_status, kind}.
    ``obligations``: confirmed obligations, each with counterparty_id,
    expected_amount, expected_day, label.
    """
    rows = []
    for t in txns:
        d = _d(t.get("date"))
        if d is None or not t.get("raw_merchant"):
            continue
        key = counterparty_key(t["raw_merchant"])
        rows.append({
            "id": t.get("id"), "date": d, "amount": float(t.get("amount") or 0),
            "key": key, "cat": category_names.get(t.get("category_id") or "", "Other"),
            "name": parties.get(key, {}).get("name") or t["raw_merchant"],
        })
    if not rows:
        return []
    rows.sort(key=lambda r: r["date"])
    data_end = rows[-1]["date"]
    window_start = data_end - datetime.timedelta(days=window_days)

    def role(key: str) -> Optional[str]:
        p = parties.get(key) or {}
        return p.get("role") if p.get("role_status") in ("confirmed", "suggested") else None

    confirmed_ob_cp = {o["counterparty_id"] for o in obligations}
    ob_keys = {k for k, p in parties.items() if p.get("id") in confirmed_ob_cp}
    landlord_keys = {k for k, p in parties.items()
                     if p.get("role") == "landlord" and p.get("role_status") == "confirmed"}
    flatmate_keys = {k for k, p in parties.items()
                     if p.get("role") == "flatmate" and p.get("role_status") == "confirmed"}
    exempt = ob_keys | landlord_keys          # expected, scheduled money

    debits = [r for r in rows if r["amount"] > 0]
    out: list[dict] = []
    large_ids: set[str] = set()

    # Payments to one payee on one day are one purchase (JAIHIND: Rs 17,775 +
    # Rs 10,320 on 5 Apr is one Rs 28,095 furniture order, not two alerts).
    grouped: dict[tuple[str, datetime.date], dict] = {}
    for r in debits:
        g = grouped.setdefault((r["key"], r["date"]), {**r, "amount": 0.0, "ids": []})
        g["amount"] += r["amount"]
        g["ids"].append(r["id"])
    events = sorted(grouped.values(), key=lambda e: e["date"])

    # "Big" is relative to a typical MONTH of spending, not a typical payment:
    # with dozens of Rs 20 teas the median payment is tiny and everything would
    # score 100. A month counts once it has real volume (not a sparse import tail).
    month_spend: dict[tuple[int, int], float] = defaultdict(float)
    for r in debits:
        month_spend[(r["date"].year, r["date"].month)] += r["amount"]
    _vals = sorted(month_spend.values())
    _mid = median(_vals) if _vals else 0.0
    typical_month = median([v for v in _vals if v >= 0.25 * _mid] or [_mid or 1.0])

    def _weight(amount: float) -> float:
        return min(1.0, amount / typical_month) if typical_month > 0 else 0.0

    # 1. Unusually large payment ------------------------------------------------
    for i, r in enumerate(events):
        if r["date"] < window_start or r["key"] in exempt or r["amount"] < LARGE_MIN_AMOUNT:
            continue
        lookback = r["date"] - datetime.timedelta(days=90)
        prior = [x["amount"] for x in events[:i] if x["date"] >= lookback]
        if len(prior) < 10:
            prior = [x["amount"] for x in events[:i]] or [x["amount"] for x in events]
        base = median(prior)
        if base <= 0 or r["amount"] < LARGE_BASELINE_MULTIPLE * base:
            continue
        before = [x["amount"] for x in events[:i] if x["key"] == r["key"]]
        if before and r["amount"] < 2 * max(before):
            continue          # big, but normal for this payee
        share = r["amount"] / typical_month if typical_month else 0
        first = " It's the first time you've paid them." if not before else ""
        parts = f" ({len(r['ids'])} payments that day)" if len(r["ids"]) > 1 else ""
        out.append(_alert(
            "large_payment", f"{r['key']}:{r['date']}", r["key"],
            45 + 30 * _weight(r["amount"]),
            f"Unusually large: {_inr(r['amount'])} to {r['name']}",
            f"{_inr(r['amount'])}{parts} on {r['date']:%d %b %Y} — about "
            f"{share:.0%} of a typical month's spending ({_inr(typical_month)}).{first}",
            r["amount"], r["date"], r["ids"],
        ))
        large_ids.update(r["ids"])

    # 2. Possible double payment -------------------------------------------------
    by_key: dict[str, list[dict]] = defaultdict(list)
    for r in debits:
        by_key[r["key"]].append(r)
    for key, items in by_key.items():
        if key in exempt or role(key) in ("flatmate", "landlord"):
            continue
        for a, b in zip(items, items[1:]):
            if (b["date"] < window_start or a["amount"] != b["amount"]
                    or a["amount"] < DUPLICATE_MIN_AMOUNT
                    or (b["date"] - a["date"]).days > DUPLICATE_MAX_GAP_DAYS):
                continue
            same_day = a["date"] == b["date"]
            out.append(_alert(
                "possible_duplicate", f"{a['id']}:{b['id']}", key,
                65 if same_day else 55,
                f"Paid twice? {_inr(a['amount'])} to {a['name']}",
                f"Two payments of exactly {_inr(a['amount'])} to {a['name']} "
                f"{'on the same day' if same_day else 'within ' + str((b['date'] - a['date']).days) + ' days'} "
                f"({a['date']:%d %b} and {b['date']:%d %b}). If only one was intended, "
                f"it's worth asking for a refund.",
                a["amount"], b["date"], [a["id"], b["id"]],
            ))

    # 3. First payment to someone new, and large ------------------------------
    seen: set[str] = set()
    for r in events:
        new = r["key"] not in seen
        seen.add(r["key"])
        if (new and r["date"] >= window_start and r["amount"] >= NEW_PAYEE_MIN_AMOUNT
                and r["key"] not in exempt and not set(r["ids"]) & large_ids):
            out.append(_alert(
                "new_payee", f"{r['key']}", r["key"], 45,
                f"New payee: {_inr(r['amount'])} to {r['name']}",
                f"Your first payment to {r['name']}, {_inr(r['amount'])} on "
                f"{r['date']:%d %b %Y}. If you don't recognise it, check it.",
                r["amount"], r["date"], r["ids"],
            ))

    # 4. Category spike vs. the months before (complete months only) ---------
    month_total: dict[tuple[int, int], float] = defaultdict(float)
    month_cat: dict[tuple[int, int], dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in debits:
        ym = (r["date"].year, r["date"].month)
        month_total[ym] += r["amount"]
        month_cat[ym][r["cat"]] += r["amount"]
    months = sorted(month_total)
    last_complete = (data_end.year, data_end.month) if data_end.day >= 28 else (
        months[-2] if len(months) >= 2 else None)
    if last_complete and last_complete in month_cat:
        # A baseline month must be a real month of data, not a sparse import tail.
        typical = median(month_total.values())
        prev = [m for m in months if m < last_complete
                and month_total[m] >= 0.25 * typical][-3:]
        if len(prev) >= 2:
            for cat, amt in month_cat[last_complete].items():
                if cat in _SPIKE_IGNORED:
                    continue
                avg = sum(month_cat[m].get(cat, 0.0) for m in prev) / len(prev)
                if avg <= 0:
                    continue
                ratio, delta = amt / avg, amt - avg
                explained = sum(r["amount"] for r in debits
                                if r["id"] in large_ids and r["cat"] == cat
                                and (r["date"].year, r["date"].month) == last_complete)
                if explained >= 0.5 * delta:
                    continue      # one big payment already raised says it all
                if ratio >= SPIKE_RATIO and delta >= SPIKE_MIN_DELTA:
                    out.append(_alert(
                        "category_spike", f"{cat}:{last_complete[0]}-{last_complete[1]:02d}", cat,
                        50 + 25 * _weight(delta),
                        f"{cat} jumped in {_month_name(last_complete)}: {_inr(amt)}",
                        f"{_inr(amt)} on {cat} in {_month_name(last_complete)}, {ratio:.1f}x "
                        f"your average of {_inr(avg)} over "
                        f"{', '.join(_month_name(m) for m in prev)}.",
                        amt, datetime.date(*last_complete, 1), [],
                    ))

    # 5. Rent: you covered more than your share, and nobody has paid you back --
    rent_obs = [o for o in obligations
                if any(parties.get(k, {}).get("id") == o["counterparty_id"] for k in landlord_keys)]
    share = sum(float(o["expected_amount"]) for o in rent_obs)
    if share > 0 and landlord_keys:
        rent_by_month: dict[tuple[int, int], list[dict]] = defaultdict(list)
        for r in debits:
            if r["key"] in landlord_keys:
                rent_by_month[(r["date"].year, r["date"].month)].append(r)
        for ym, items in rent_by_month.items():
            month_start = datetime.date(ym[0], ym[1], 1)
            if month_start < window_start.replace(day=1):
                continue
            paid = sum(x["amount"] for x in items)
            if paid < RENT_COVERED_RATIO * share:
                continue
            if any(x["id"] in ledger_tx_ids for x in items):
                continue      # the user recorded the split: a fact, tracked in the ledger
            extra = paid - share
            until = month_start + datetime.timedelta(days=REPAYMENT_LOOKAHEAD_DAYS)
            if data_end < until:
                continue      # the data can't show a repayment yet — don't judge early
            back = [r for r in rows if r["amount"] < 0 and r["key"] in flatmate_keys
                    and month_start <= r["date"] <= until]
            repaid = sum(-r["amount"] for r in back)
            if repaid >= REPAID_FRACTION * extra:
                continue
            # Money in of about the covered amount from someone NOT marked as a
            # flatmate may be the repayment under a spelling we can't connect
            # (a bank name vs the GPay name). Point at it; never assume it.
            maybe = [r for r in rows if r["amount"] < 0 and r["key"] not in flatmate_keys
                     and month_start <= r["date"] <= until
                     and abs(-r["amount"] - extra) <= 0.1 * extra]
            hint = "".join(
                f" Possible repayment: {_inr(-r['amount'])} from {r['name']} on "
                f"{r['date']:%d %b} — if that's your flatmate, link them on People."
                for r in maybe[:2])
            who = ", ".join(sorted({parties[k]["name"] for k in flatmate_keys})) or None
            split = "; ".join(f"{x['name']} {_inr(x['amount'])}" for x in items)
            tail = (f"Repayments from {who} since {month_start:%d %b}: {_inr(repaid)}. "
                    if who else "No flatmate is marked yet — mark them on People. ")
            out.append(_alert(
                "rent_covered", f"{ym[0]}-{ym[1]:02d}", "rent",
                65,
                f"You covered {_inr(extra)} of rent in {_month_name(ym)}",
                f"Rent paid in {_month_name(ym)}: {_inr(paid)} ({split}). Your share is "
                f"{_inr(share)}. {tail}Checked up to {until:%d %b %Y} — if it was "
                f"repaid in cash, mark this resolved.{hint}",
                extra, items[-1]["date"], [x["id"] for x in items],
            ))

    # 6. A confirmed monthly commitment that didn't happen ----------------------
    by_cp = {p.get("id"): k for k, p in parties.items()}
    for o in obligations:
        key = by_cp.get(o["counterparty_id"])
        day = int(o.get("expected_day") or 1)
        if not key:
            continue
        m = window_start.replace(day=1)
        while m <= data_end:
            due = m + datetime.timedelta(days=min(day, 28) - 1 + MISSED_GRACE_DAYS)
            has_history = any(r["key"] == key and r["date"] < m for r in debits)
            if due <= data_end and has_history:
                paid = sum(r["amount"] for r in debits if r["key"] == key
                           and (r["date"].year, r["date"].month) == (m.year, m.month))
                if paid < 0.5 * float(o["expected_amount"]):
                    out.append(_alert(
                        "missed_commitment", f"{o['counterparty_id']}:{m:%Y-%m}", key, 60,
                        f"No {o['label']} payment found for {m:%b %Y}",
                        f"{o['label']} is usually {_inr(float(o['expected_amount']))} around "
                        f"day {day}, but nothing to {parties[key]['name']} shows up in "
                        f"{m:%b %Y}. If you paid another way (cash, another account not "
                        f"uploaded yet), mark this resolved.",
                        float(o["expected_amount"]), due, [],
                    ))
            m = (m.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)

    return out


# --------------------------------------------------------------------------- budgets


def budget_alerts(evaluations: list[dict], names: dict[str, str]) -> list[dict]:
    """Pure: alerts from per-month budget evaluations (see services/budgets.py)."""
    out = []
    for ev in evaluations:
        month = ev["month"]
        label = datetime.date.fromisoformat(month + "-01").strftime("%b %Y")
        through = ev["covered_through"]
        for b in ev["budgets"]:
            cat = names.get(b["category_id"], "a category")
            if b["state"] == "over":
                out.append(_alert(
                    "budget_over", f"{b['category_id']}:{month}", cat,
                    55 + min(20, (b["pct"] - 100) / 5),
                    f"Over budget on {cat} in {label}",
                    f"{_inr(b['spent'])} spent on {cat} against a {_inr(b['monthly_limit'])} "
                    f"budget ({b['pct']:.0f}%)"
                    + ("" if ev["complete"] else
                       f", with data only through {datetime.date.fromisoformat(through):%d %b}")
                    + ".",
                    b["spent"] - b["monthly_limit"], _d(through), [],
                ))
            elif b["state"] == "on_pace_over":
                out.append(_alert(
                    "budget_pace", f"{b['category_id']}:{month}", cat, 52,
                    f"{cat} is on pace to go over in {label}",
                    f"{_inr(b['spent'])} so far against {_inr(b['monthly_limit'])} with data "
                    f"through {datetime.date.fromisoformat(through):%d %b}; at this rate the "
                    f"month ends near {_inr(b['projected'])}.",
                    b["projected"] - b["monthly_limit"], _d(through), [],
                ))
    return out


def budget_candidates(db: Client, user_id: str) -> list[dict]:
    from app.services import budgets as bsvc

    txns, budgets, member_map, names = bsvc.load(db, user_id)
    if not budgets:
        return []
    dates = [d for d in (_d(t.get("date")) for t in txns) if d]
    if not dates:
        return []
    end = max(dates)
    start = end - datetime.timedelta(days=WINDOW_DAYS)
    months, m = [], start.replace(day=1)
    while m <= end:
        months.append((m.year, m.month))
        m = (m.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    shares = bsvc.split_shares(db, user_id)
    evals = [bsvc.evaluate(txns, budgets, member_map, ym, shares) for ym in months]
    return budget_alerts(evals, names)


# --------------------------------------------------------------------------- DB


def scan_alerts(db: Client, user_id: str) -> dict[str, int]:
    """Run the detectors for ONE user and store new alerts. Idempotent."""
    g = load_graph(db, user_id)
    names = {c["id"]: c["name"] for c in g["categories"]}
    owner = {a["alias_key"]: a["counterparty_id"] for a in g["aliases"]}
    cps = {c["id"]: c for c in g["counterparties"]}
    parties: dict[str, dict] = {}
    for key, cp_id in owner.items():
        cp = cps.get(cp_id)
        if cp:
            parties[key] = {"id": cp["id"], "name": cp["name"], "role": cp.get("role"),
                            "role_status": cp.get("role_status"), "kind": cp.get("kind")}
    obligations = [o for o in g["obligations"] if o.get("status") == "confirmed"]

    try:
        from app.services.ledger import ledger_transaction_ids
        recorded = ledger_transaction_ids(db, user_id)
    except Exception:          # a DB without migration 011
        recorded = set()
    candidates = detect(g["txns"], category_names=names, parties=parties,
                        obligations=obligations, ledger_tx_ids=recorded)
    try:
        candidates += budget_candidates(db, user_id)
    except Exception:          # a DB without migration 012
        pass

    suppressed = {
        (s["detector"], s["subject_key"])
        for s in (db.table("alert_suppressions").select("detector,subject_key")
                  .eq("user_id", user_id).execute().data or [])
    }
    existing = {
        a["fingerprint"]
        for a in fetch_all(db.table("alerts").select("fingerprint").eq("user_id", user_id))
    }
    fresh = [c for c in candidates
             if c["fingerprint"] not in existing
             and (c["detector"], c["subject_key"]) not in suppressed]
    fresh.sort(key=lambda c: c["severity"], reverse=True)

    shown = 0
    rows = []
    for c in fresh:
        visible = shown < MAX_NEW_VISIBLE and c["severity"] >= MIN_VISIBLE_SEVERITY
        shown += visible
        rows.append({**c, "user_id": user_id, "visible": visible})
    if rows:
        db.table("alerts").insert(rows).execute()

    # Reconcile: an open alert whose evidence is gone (a repayment arrived, a
    # missing payment showed up in a later import) closes itself. Only alerts
    # still inside the scanned window — older ones simply weren't re-checked.
    closed = 0
    dates = [d for d in (_d(t.get("date")) for t in g["txns"]) if d]
    if dates:
        window_start = max(dates) - datetime.timedelta(days=WINDOW_DAYS)
        live = {c["fingerprint"] for c in candidates}
        stale = [
            a for a in (db.table("alerts").select("id,fingerprint,occurred_on")
                        .eq("user_id", user_id).eq("status", "open").execute().data or [])
            if a["fingerprint"] not in live
            and (_d(a.get("occurred_on")) or window_start) >= window_start
        ]
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for a in stale:
            db.table("alerts").update({"status": "resolved", "updated_at": now}).eq(
                "id", a["id"]).eq("user_id", user_id).execute()
        closed = len(stale)

    return {"candidates": len(candidates), "new": len(rows), "new_visible": shown,
            "auto_resolved": closed,
            "suppressed": sum(1 for c in candidates
                              if (c["detector"], c["subject_key"]) in suppressed)}


def update_alert(db: Client, user_id: str, alert_id: str, *, status: str,
                 suppress: bool = False) -> dict[str, Any]:
    """Resolve or dismiss one of the user's alerts; ``suppress`` also stops that
    detector from raising anything about the same payee/category again."""
    rows = db.table("alerts").select("id,detector,subject_key").eq("id", alert_id).eq(
        "user_id", user_id).execute().data or []
    if not rows:
        raise LookupError("alert not found")
    a = rows[0]
    db.table("alerts").update({
        "status": status,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }).eq("id", alert_id).eq("user_id", user_id).execute()
    if suppress and a.get("subject_key"):
        db.table("alert_suppressions").upsert(
            {"user_id": user_id, "detector": a["detector"], "subject_key": a["subject_key"]},
            on_conflict="user_id,detector,subject_key",
        ).execute()
    return {"id": alert_id, "status": status, "suppressed": bool(suppress)}
