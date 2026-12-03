"""The ontology layer: who and what the money moves between.

A transaction only carries a raw string. This module turns those strings into
**counterparties** — one real-world party per user (a shop, a person, you) with
every spelling it appears under — and derives, from evidence in the user's own
transactions, *suggestions* about what each party is to them (landlord, friend or
flatmate, regular vendor) and which payments are recurring **obligations**.

Two rules it never breaks:
  * A suggestion is never a fact. Roles and obligations are stored as
    ``suggested`` with the evidence spelled out; only the user's confirmation makes
    them ``confirmed``, and a sync never overwrites a confirmed or dismissed one.
  * Nothing is guessed from a person's name. Evidence is only ever money flow,
    cadence, or a category the user already chose.

The pure functions (``counterparty_key`` … ``suggest_obligation``) are DB-free and
unit-tested; ``sync_counterparties`` / ``confirm_counterparty`` /
``merge_counterparties`` are the DB side, always scoped by ``user_id``.
"""

from __future__ import annotations

import datetime
import logging
import re
from collections import Counter, defaultdict
from statistics import median
from typing import Any, Optional

from supabase import Client

from app.core.paging import fetch_all
from app.services.categorizer import SUB_BRAND_CATEGORY, rule_category
from app.services.merchant import BRAND_NAMES, canonical_merchant

logger = logging.getLogger("tally.ontology")

# Words that only a business puts in its UPI name. Matched on the normalised key
# (no spaces), so each must be distinctive enough not to sit inside a person's
# name — "MART" alone would hit "MARTIN", hence the longer forms.
_BUSINESS_MARKERS = (
    "PVTLTD", "PRIVATELIMITED", "LIMITED", "LTD", "LLP", "ENTERPRISE", "TRADERS",
    "TRADING", "SUPERMART", "STORES", "GENERALSTORE", "MEDICAL", "CHEMIST",
    "PHARMA", "HOSPITAL", "CLINIC", "RESTAURANT", "CAFE", "BAKERY", "SWEETS",
    "CENTER", "CENTRE", "SERVICES", "SOLUTIONS", "TECHNOLOGIES", "INDIA",
    "COOPERATIVE", "SOCIETY", "PETROLEUM", "FILLING", "HOSIERY", "KIRANA",
    "PROVISION", "BOOTHOUSE", "OPTICAL", "ELECTRONICS", "FURNITURE", "TEMPLE",
)

# Role → the category its payments belong to, applied only when the user
# confirms the role without choosing a category themselves.
ROLE_DEFAULT_CATEGORY = {"landlord": "Rent"}

ROLES = ("landlord", "flatmate", "friend", "family", "regular_vendor", "service",
         "employer", "friend_or_flatmate", "self")


def _norm(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (raw or "").upper())


def counterparty_key(raw: str) -> str:
    """The identity key: a known brand collapses to the brand (every Amazon
    spelling is one party), anything else to its upper-case alphanumerics — which
    is what merges "OM TRIPATHI" with "OMTRIPATHI". A sub-brand whose category
    differs from its parent (Swiggy Instamart is groceries, Swiggy is meals) stays
    its own party, so one decision about "Swiggy" can't re-file the other."""
    key = _norm(raw)
    for token in SUB_BRAND_CATEGORY:
        if token in key:
            return token
    brand = canonical_merchant(raw or "")
    if brand in BRAND_NAMES:
        return _norm(brand)
    return _norm(raw)


def _display_name(spellings: Counter) -> str:
    """Brand name if it is a brand; otherwise the most-used spelling, preferring
    one that already has spaces ("OM TRIPATHI" over "OMTRIPATHI")."""
    any_raw = next(iter(spellings))
    brand = canonical_merchant(any_raw)
    if brand in BRAND_NAMES:
        return brand
    spaced = [s for s in spellings if " " in s.strip()]
    pool = spaced or list(spellings)
    return max(pool, key=lambda s: (spellings[s], len(s)))


def _parse_date(value: Any) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def build_profiles(txns: list[dict], category_names: dict[str, str]) -> dict[str, dict]:
    """Group transactions into one profile per counterparty key.

    ``txns`` rows need ``raw_merchant``, ``amount`` (positive = money out), ``date``
    and ``category_id``. ``category_names`` maps category id → name.
    """
    profiles: dict[str, dict] = {}
    for t in txns:
        raw = (t.get("raw_merchant") or "").strip()
        if not raw:
            continue
        key = counterparty_key(raw)
        if not key:
            continue
        p = profiles.setdefault(key, {
            "key": key, "spellings": Counter(), "alias_keys": {},
            "out_total": 0.0, "in_total": 0.0, "count_out": 0, "count_in": 0,
            "first": None, "last": None, "categories": Counter(), "debits": [],
        })
        p["spellings"][raw] += 1
        p["alias_keys"].setdefault(_norm(raw), raw)
        amt = float(t.get("amount") or 0)
        d = _parse_date(t.get("date"))
        if amt > 0:
            p["out_total"] += amt
            p["count_out"] += 1
            if d:
                p["debits"].append((d, amt))
        elif amt < 0:
            p["in_total"] += -amt
            p["count_in"] += 1
        if d:
            p["first"] = d if p["first"] is None or d < p["first"] else p["first"]
            p["last"] = d if p["last"] is None or d > p["last"] else p["last"]
        cat = category_names.get(t.get("category_id") or "")
        if cat:
            p["categories"][cat] += 1
    for p in profiles.values():
        p["name"] = _display_name(p["spellings"])
        p["out_total"] = round(p["out_total"], 2)
        p["in_total"] = round(p["in_total"], 2)
    return profiles


def suggest_kind(profile: dict) -> str:
    """'business' only on positive evidence (a known brand, a business word in
    the name, or a category rule match); otherwise 'unknown' — a bare name could
    be a person or a small shop, and only the user knows which."""
    if canonical_merchant(profile["name"]) in BRAND_NAMES:
        return "business"
    for raw in profile["spellings"]:
        key = _norm(raw)
        if any(m in key for m in _BUSINESS_MARKERS):
            return "business"
        if rule_category(raw):
            return "business"
    return "unknown"


def _inr(x: float) -> str:
    return f"₹{x:,.0f}"


# The rent pattern (from how the user actually pays rent): the same sizeable
# amount, paid in the first days of the month, more than once — either to two
# payees within a few days (rent split across a landlord family) or to the same
# payee in different months.
RENT_MAX_DAY = 5
RENT_MIN_AMOUNT = 3000
RENT_SPAN_DAYS = 7
_SAME_AMOUNT = 0.005  # rent repeats exactly; 0.5% only absorbs paise/rounding
# Categories that say "this is not a landlord" when the user or rules already
# filed the payee's money there. Rent/Other/Transfers say nothing either way.
_NEUTRAL_FOR_RENT = {"Rent", "Other", "Transfers"}


def detect_rent_like(profiles: dict[str, dict]) -> dict[str, str]:
    """``{counterparty_key: evidence}`` for payees whose payments match the rent
    pattern. Businesses never qualify (a bill paid on the 2nd is not rent)."""
    def _eligible(p: dict) -> bool:
        if suggest_kind(p) == "business":
            return False
        top = p["categories"].most_common(1)
        # Filed under a real non-rent category (JAIHIND -> Shopping): not a landlord.
        return not top or top[0][0] in _NEUTRAL_FOR_RENT

    candidates = [
        (d, amt, key)
        for key, p in profiles.items()
        if _eligible(p)
        for d, amt in p["debits"]
        if d.day <= RENT_MAX_DAY and amt >= RENT_MIN_AMOUNT
    ]
    out: dict[str, str] = {}
    for i, (d, amt, key) in enumerate(candidates):
        if key in out:
            continue
        for j, (d2, amt2, key2) in enumerate(candidates):
            if i == j or abs(amt - amt2) > _SAME_AMOUNT * max(amt, amt2):
                continue
            gap = abs((d - d2).days)
            if gap <= RENT_SPAN_DAYS and key2 != key:
                other = profiles[key2]["name"]
                when = "the same day" if gap == 0 else f"within {gap} days"
                out[key] = (f"{_inr(amt)} paid on day {d.day}, and the same amount to "
                            f"{other} {when} — an early-month repeat like this is usually rent")
                break
            if key2 == key and (d.year, d.month) != (d2.year, d2.month):
                first, second = sorted([d, d2])
                out[key] = (f"{_inr(amt)} paid early in the month in both "
                            f"{first.strftime('%b %Y')} (day {first.day}) and "
                            f"{second.strftime('%b %Y')} (day {second.day}) — looks like rent")
                break
            if key2 == key and gap <= RENT_SPAN_DAYS:
                out[key] = (f"{_inr(amt)} paid twice early in the month within {gap} days "
                            f"— looks like rent")
                break
    return out


def suggest_role(
    profile: dict, kind: str, rent_evidence: Optional[str] = None
) -> Optional[tuple[str, str]]:
    """``(role, evidence)`` from money flow, the rent pattern and the user's own
    categories, or None."""
    rent = profile["categories"].get("Rent", 0)
    if rent:
        evidence = f"{rent} payment(s) to them are already filed under Rent"
        return ("landlord", f"{evidence}; {rent_evidence}" if rent_evidence else evidence)
    if kind == "business":
        return None
    if rent_evidence:
        return ("landlord", rent_evidence)
    if profile["out_total"] > 0 and profile["in_total"] > 0:
        return ("friend_or_flatmate",
                f"Money goes both ways: you paid {_inr(profile['out_total'])} "
                f"({profile['count_out']}x), they paid you {_inr(profile['in_total'])} "
                f"({profile['count_in']}x)")
    if profile["count_out"] >= 5:
        avg = profile["out_total"] / profile["count_out"]
        if avg <= 500:
            return ("regular_vendor",
                    f"{profile['count_out']} small payments averaging {_inr(avg)}")
    return None


def suggest_obligation(profile: dict, *, min_months: int = 2) -> Optional[dict]:
    """A monthly commitment: the largest payment of each month, in >= ``min_months``
    distinct months, within 10% of each other and within ~6 days of the same
    day-of-month. Looser than ``recurring.detect_recurring`` (3 hits, any merchant)
    on purpose — a new rent has only two months of history — which is acceptable
    because the result is a suggestion the user confirms, not a fact."""
    by_month: dict[tuple[int, int], tuple[datetime.date, float]] = {}
    for d, amt in profile["debits"]:
        ym = (d.year, d.month)
        if ym not in by_month or amt > by_month[ym][1]:
            by_month[ym] = (d, amt)
    if len(by_month) < min_months:
        return None
    amounts = [a for _, a in by_month.values()]
    days = [d.day for d, _ in by_month.values()]
    med_amt = median(amounts)
    if med_amt < 100 or any(abs(a - med_amt) > 0.10 * med_amt for a in amounts):
        return None
    # Day-of-month is circular (the 30th and the 2nd are 3 days apart), so the
    # typical day is the one closest to all of them around the month, not the
    # arithmetic median (which would put 30 and 2 at the 16th).
    def _dist(a: int, b: int) -> int:
        return min(abs(a - b), 31 - abs(a - b))

    med_day = min(range(1, 32), key=lambda c: (max(_dist(c, d) for d in days), c))
    if any(_dist(d, med_day) > 6 for d in days):
        return None
    months = sorted(by_month)
    return {
        "expected_amount": round(med_amt, 2),
        "expected_day": med_day,
        "months": len(months),
        "evidence": (f"{_inr(med_amt)} paid around day {med_day} in "
                     f"{len(months)} months "
                     f"({', '.join(datetime.date(y, m, 1).strftime('%b %Y') for y, m in months)})"),
    }


# --------------------------------------------------------------------------- DB


def _user_categories(db: Client, user_id: str) -> list[dict]:
    return db.table("categories").select("id,name").or_(
        f"user_id.is.null,user_id.eq.{user_id}"
    ).execute().data or []


def load_graph(db: Client, user_id: str) -> dict[str, Any]:
    """Everything the ontology endpoints need, for ONE user."""
    cats = _user_categories(db, user_id)
    txns = fetch_all(db.table("transactions").select(
        "id,date,amount,raw_merchant,category_id").eq("user_id", user_id))
    cps = fetch_all(db.table("counterparties").select("*").eq("user_id", user_id))
    aliases = fetch_all(db.table("counterparty_aliases").select(
        "counterparty_id,alias_key,raw_example").eq("user_id", user_id))
    obligations = fetch_all(db.table("obligations").select("*").eq("user_id", user_id))
    return {"categories": cats, "txns": txns, "counterparties": cps,
            "aliases": aliases, "obligations": obligations}


def sync_counterparties(db: Client, user_id: str) -> dict[str, int]:
    """Create/extend counterparties from the user's transactions. Idempotent.

    Never overwrites a role the user confirmed or dismissed, a kind they set, or
    an obligation they confirmed or dismissed.
    """
    g = load_graph(db, user_id)
    names = {c["id"]: c["name"] for c in g["categories"]}
    profiles = build_profiles(g["txns"], names)
    rent_like = detect_rent_like(profiles)

    cp_by_id = {c["id"]: c for c in g["counterparties"]}
    cp_by_name = {c["name"]: c for c in g["counterparties"]}
    alias_owner = {a["alias_key"]: a["counterparty_id"] for a in g["aliases"]}
    ob_by_cp = {o["counterparty_id"]: o for o in g["obligations"]}
    stats = Counter()

    for key, p in profiles.items():
        owner_id = next((alias_owner[k] for k in [key, *p["alias_keys"]] if k in alias_owner), None)
        cp = cp_by_id.get(owner_id) if owner_id else cp_by_name.get(p["name"])
        kind = suggest_kind(p)
        role = suggest_role(p, kind if not cp or cp["kind"] == "unknown" else cp["kind"],
                            rent_like.get(key))

        if cp is None:
            row = {"user_id": user_id, "name": p["name"], "kind": kind}
            if role:
                row.update(role=role[0], role_status="suggested", role_evidence=role[1])
            cp = (db.table("counterparties").insert(row).execute().data or [None])[0]
            if not cp:
                continue
            cp_by_id[cp["id"]] = cp
            stats["created"] += 1
        else:
            patch: dict[str, Any] = {}
            if cp["kind"] == "unknown" and kind != "unknown":
                patch["kind"] = kind
            if role and cp.get("role_status") in (None, "suggested"):
                if (cp.get("role"), cp.get("role_evidence")) != role:
                    patch.update(role=role[0], role_status="suggested", role_evidence=role[1])
            elif not role and cp.get("role_status") == "suggested":
                # The evidence behind an unconfirmed suggestion is gone (a rule got
                # stricter, or the user re-filed the payee): withdraw it.
                patch.update(role=None, role_status=None, role_evidence=None)
            if patch:
                patch["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                db.table("counterparties").update(patch).eq("id", cp["id"]).eq(
                    "user_id", user_id).execute()
                stats["updated"] += 1

        new_aliases = [
            {"user_id": user_id, "counterparty_id": cp["id"], "alias_key": k, "raw_example": raw}
            for k, raw in {key: p["name"], **p["alias_keys"]}.items()
            if k not in alias_owner
        ]
        if new_aliases:
            db.table("counterparty_aliases").insert(new_aliases).execute()
            for a in new_aliases:
                alias_owner[a["alias_key"]] = cp["id"]
            stats["aliases"] += len(new_aliases)

        ob = suggest_obligation(p)
        existing = ob_by_cp.get(cp["id"])
        if ob and (existing is None or existing["status"] == "suggested"):
            label_role = cp.get("role") or (role[0] if role else None)
            label = ("Rent" if label_role == "landlord" else p["name"])
            row = {"user_id": user_id, "counterparty_id": cp["id"], "label": label,
                   "expected_amount": ob["expected_amount"], "expected_day": ob["expected_day"],
                   "cadence": "monthly", "status": "suggested", "evidence": ob["evidence"]}
            if existing is None:
                db.table("obligations").insert(row).execute()
                stats["obligations"] += 1
            else:
                db.table("obligations").update(row).eq("id", existing["id"]).eq(
                    "user_id", user_id).execute()

    return dict(stats)


def _member_raw_merchants(g: dict, cp_id: str) -> list[str]:
    """Every raw_merchant string in the user's transactions that belongs to ``cp_id``."""
    keys = {a["alias_key"] for a in g["aliases"] if a["counterparty_id"] == cp_id}
    raws = {t["raw_merchant"] for t in g["txns"] if t.get("raw_merchant")}
    return sorted(r for r in raws if _norm(r) in keys or counterparty_key(r) in keys)


def confirm_counterparty(
    db: Client,
    user_id: str,
    cp_id: str,
    *,
    role: Optional[str] = None,
    role_status: Optional[str] = None,
    kind: Optional[str] = None,
    name: Optional[str] = None,
    default_category_id: Optional[str] = None,
) -> dict[str, Any]:
    """Apply the user's decision about a counterparty.

    Confirming a category propagates it the way a triage decision does — every
    transaction under every spelling of this party gets it, and each spelling is
    written to ``learning_records`` as a ``user`` decision, so the existing
    import pipeline applies it to future statements with no new code path.
    """
    g = load_graph(db, user_id)
    cp = next((c for c in g["counterparties"] if c["id"] == cp_id), None)
    if cp is None:
        raise LookupError("counterparty not found")

    patch: dict[str, Any] = {}
    if name:
        patch["name"] = name.strip()
    if kind:
        patch["kind"] = kind
    if role is not None:
        patch["role"] = role or None
        patch["role_status"] = role_status or ("confirmed" if role else None)
    elif role_status:
        patch["role_status"] = role_status

    cat_ids = {c["id"]: c["name"] for c in g["categories"]}
    name_to_id = {v: k for k, v in cat_ids.items()}
    final_role = patch.get("role", cp.get("role"))
    final_status = patch.get("role_status", cp.get("role_status"))
    if default_category_id is None and final_status == "confirmed":
        default_category_id = name_to_id.get(ROLE_DEFAULT_CATEGORY.get(final_role or "", ""))
    if default_category_id:
        if default_category_id not in cat_ids:
            raise LookupError("category not found")
        patch["default_category_id"] = default_category_id

    if patch:
        patch["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        db.table("counterparties").update(patch).eq("id", cp_id).eq("user_id", user_id).execute()

    updated = 0
    skipped: list[str] = []
    if default_category_id:
        raws = _member_raw_merchants(g, cp_id)
        # A spelling the user already decided differently is OFF LIMITS — the same
        # rule /recategorize follows. One counterparty can fold many spellings
        # (every Amazon variant), and the user may have filed one of them on
        # purpose; that decision is the only durable record of what they chose.
        decided = {
            _norm(r["raw_merchant"]): r["category_id"]
            for r in fetch_all(db.table("learning_records").select("raw_merchant,category_id")
                               .eq("user_id", user_id).eq("source", "user"))
            if r.get("raw_merchant")
        }
        skipped = [r for r in raws if decided.get(_norm(r)) not in (None, default_category_id)]
        raws = [r for r in raws if r not in skipped]
        if raws:
            res = db.table("transactions").update(
                {"category_id": default_category_id, "confidence_score": 1.0}
            ).eq("user_id", user_id).in_("raw_merchant", raws).execute()
            updated = len(res.data or [])
            db.table("learning_records").upsert(
                [{"user_id": user_id, "raw_merchant": r,
                  "category_id": default_category_id, "source": "user"} for r in raws],
                on_conflict="user_id,raw_merchant",
            ).execute()
    return {"counterparty_id": cp_id, "transactions_updated": updated,
            "skipped_user_decisions": skipped, **patch}


def link_spellings(db: Client, user_id: str, pairs: list[tuple]) -> dict[str, int]:
    """Teach the ontology that two spellings are one party, from hard evidence.

    ``pairs`` are (known_raw, new_raw) where both rows carry the SAME UPI
    reference — one payment seen twice (Google Pay calls him
    "SATHISHREDDYVADICHERLA", the bank "SATHISH REDDY"). The new spelling becomes
    an alias of the known spelling's counterparty, so the bank's other payments
    to him (NEFT, later months) land on the same person.

    Only fills a gap: a spelling that already belongs to a party is never moved
    (that would be a merge, which stays the user's decision).

    A pair may carry a third item, the payment app's spelling. A party that is
    still named after the bank's spelling is renamed to it, so the name you see
    doesn't depend on which statement was imported first. A name that isn't one
    of the two spellings (one you chose) is never changed.
    """
    stats = Counter()
    if not pairs:
        return dict(stats)
    aliases = fetch_all(db.table("counterparty_aliases").select(
        "counterparty_id,alias_key").eq("user_id", user_id))
    owner = {a["alias_key"]: a["counterparty_id"] for a in aliases}
    newly: list[tuple[str, str]] = []
    rename: dict[str, tuple[str, set[str]]] = {}
    for pair in pairs:
        known_raw, new_raw = pair[0], pair[1]
        prefer = pair[2] if len(pair) > 2 else None
        known, new = counterparty_key(known_raw), counterparty_key(new_raw)
        if not new or known == new:
            stats["same_key"] += 1
            continue
        cp_id = owner.get(known)
        if not cp_id:
            stats["known_party_missing"] += 1
            continue
        if prefer:
            rename[cp_id] = (prefer, {known_raw, new_raw})
        if new in owner:
            if owner[new] != cp_id:
                rename.pop(cp_id, None)
            stats["linked" if owner[new] == cp_id else "conflict_left_alone"] += 1
            continue
        db.table("counterparty_aliases").insert({
            "user_id": user_id, "counterparty_id": cp_id,
            "alias_key": new, "raw_example": new_raw,
        }).execute()
        owner[new] = cp_id
        newly.append((cp_id, new_raw))
        stats["linked"] += 1

    if rename:
        current = {c["id"]: c["name"] for c in db.table("counterparties").select("id,name").eq(
            "user_id", user_id).in_("id", sorted(rename)).execute().data or []}
        for cp_id, (prefer, spellings) in rename.items():
            name = current.get(cp_id)
            if not name or name == prefer or name not in spellings:
                continue
            try:
                db.table("counterparties").update({"name": prefer}).eq("id", cp_id).eq(
                    "user_id", user_id).execute()
                stats["renamed_to_app_name"] += 1
            except Exception:          # another party already has that name
                stats["rename_conflict"] += 1

    # A party the user already filed (landlord -> Rent) gets the same filing on
    # the NEW spelling only, and only where nothing was decided yet: rows that
    # are uncategorised or "Other". A row the user re-filed by hand, and a
    # spelling they decided differently, are never touched.
    if newly:
        defaults = {
            c["id"]: c["default_category_id"]
            for c in db.table("counterparties").select("id,default_category_id").eq(
                "user_id", user_id).in_("id", sorted({c for c, _ in newly})).execute().data or []
            if c.get("default_category_id")
        }
        other_ids = {c["id"] for c in _user_categories(db, user_id) if c["name"] == "Other"}
        decided = {
            r["raw_merchant"]
            for r in fetch_all(db.table("learning_records").select("raw_merchant")
                               .eq("user_id", user_id).eq("source", "user"))
        }
        for cp_id, raw in newly:
            cat = defaults.get(cp_id)
            if not cat or raw in decided:
                continue
            rows = fetch_all(db.table("transactions").select("id,category_id")
                             .eq("user_id", user_id).eq("raw_merchant", raw))
            ids = [r["id"] for r in rows if r.get("category_id") in (None, *other_ids)]
            if ids:
                db.table("transactions").update({"category_id": cat, "confidence_score": 1.0}).eq(
                    "user_id", user_id).in_("id", ids).execute()
                stats["recategorized"] += len(ids)
            db.table("learning_records").upsert(
                {"user_id": user_id, "raw_merchant": raw, "category_id": cat, "source": "user"},
                on_conflict="user_id,raw_merchant",
            ).execute()
    return dict(stats)


def merge_counterparties(db: Client, user_id: str, keep_id: str, drop_id: str) -> dict[str, Any]:
    """Fold ``drop_id`` into ``keep_id`` (both must be the user's): its spellings
    move over and it is deleted. Its obligation is dropped; a re-sync rebuilds one
    from the merged history."""
    if keep_id == drop_id:
        raise ValueError("cannot merge a counterparty into itself")
    owned = db.table("counterparties").select("id").eq("user_id", user_id).in_(
        "id", [keep_id, drop_id]).execute().data or []
    if len(owned) != 2:
        raise LookupError("counterparty not found")
    moved = db.table("counterparty_aliases").update({"counterparty_id": keep_id}).eq(
        "user_id", user_id).eq("counterparty_id", drop_id).execute().data or []
    entries_moved = _move_ledger(db, user_id, keep_id, drop_id)
    db.table("counterparties").delete().eq("id", drop_id).eq("user_id", user_id).execute()
    return {"kept": keep_id, "aliases_moved": len(moved), "ledger_entries_moved": entries_moved}


def _move_ledger(db: Client, user_id: str, keep_id: str, drop_id: str) -> int:
    """Recorded splits/settle-ups follow the person into the merge — deleting the
    dropped party would otherwise CASCADE them away. The same payment recorded
    against both (they were one person all along) is kept once."""
    try:
        entries = fetch_all(db.table("ledger_entries").select("id,transaction_id,counterparty_id")
                            .eq("user_id", user_id).in_("counterparty_id", [keep_id, drop_id]))
    except Exception:          # a DB without migration 011
        return 0
    kept_tx = {e["transaction_id"] for e in entries
               if e["counterparty_id"] == keep_id and e.get("transaction_id")}
    moved = 0
    for e in entries:
        if e["counterparty_id"] != drop_id:
            continue
        if e.get("transaction_id") and e["transaction_id"] in kept_tx:
            db.table("ledger_entries").delete().eq("id", e["id"]).eq("user_id", user_id).execute()
        else:
            db.table("ledger_entries").update({"counterparty_id": keep_id}).eq(
                "id", e["id"]).eq("user_id", user_id).execute()
            moved += 1
    return moved


def graph_view(g: dict[str, Any]) -> list[dict]:
    """Counterparties with live stats, biggest outflow first."""
    names = {c["id"]: c["name"] for c in g["categories"]}
    profiles = build_profiles(g["txns"], names)
    alias_owner = {a["alias_key"]: a["counterparty_id"] for a in g["aliases"]}
    aliases_by_cp: dict[str, list[str]] = defaultdict(list)
    for a in g["aliases"]:
        aliases_by_cp[a["counterparty_id"]].append(a["raw_example"] or a["alias_key"])
    ob_by_cp = {o["counterparty_id"]: o for o in g["obligations"] if o["status"] != "dismissed"}

    agg: dict[str, dict] = {}
    for key, p in profiles.items():
        cp_id = next((alias_owner[k] for k in [key, *p["alias_keys"]] if k in alias_owner), None)
        if not cp_id:
            continue
        a = agg.setdefault(cp_id, {"out_total": 0.0, "in_total": 0.0, "count": 0,
                                   "first": None, "last": None, "categories": Counter()})
        a["out_total"] += p["out_total"]
        a["in_total"] += p["in_total"]
        a["count"] += p["count_out"] + p["count_in"]
        a["categories"].update(p["categories"])
        for k in ("first", "last"):
            v = p[k]
            if v and (a[k] is None or (v < a[k] if k == "first" else v > a[k])):
                a[k] = v

    out = []
    for cp in g["counterparties"]:
        a = agg.get(cp["id"], {"out_total": 0.0, "in_total": 0.0, "count": 0,
                               "first": None, "last": None, "categories": Counter()})
        top = a["categories"].most_common(1)
        out.append({
            "id": cp["id"], "name": cp["name"], "kind": cp["kind"],
            "role": cp.get("role"), "role_status": cp.get("role_status"),
            "role_evidence": cp.get("role_evidence"),
            "default_category": names.get(cp.get("default_category_id") or ""),
            "aliases": sorted(set(aliases_by_cp.get(cp["id"], []))),
            "out_total": round(a["out_total"], 2), "in_total": round(a["in_total"], 2),
            "count": a["count"],
            "first_seen": a["first"].isoformat() if a["first"] else None,
            "last_seen": a["last"].isoformat() if a["last"] else None,
            "top_category": top[0][0] if top else None,
            "obligation": ob_by_cp.get(cp["id"]),
        })
    out.sort(key=lambda r: r["out_total"] + r["in_total"], reverse=True)
    return out
