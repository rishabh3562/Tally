"""Transactions API routes."""

import csv
import io
import logging
import re
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from datetime import date
from supabase import Client
from app.core.database import get_supabase
from app.core.auth import get_current_user
from app.schemas.transactions import (
    TransactionOut, CategoryPatchRequest, AssignMerchantRequest,
    ManualTransactionCreate, TransactionPatch,
)
from app.services.deduplicator import fingerprint as make_fingerprint
from app.services import llm_client
from app.services.categorizer import categorize_transaction, rule_category
from app.services.merchant import brand_tokens, canonical_merchant
from app.core.paging import fetch_all

logger = logging.getLogger("tally.transactions")

router = APIRouter(prefix="/api/transactions", tags=["transactions"])

# `,` separates clauses and `()` group them inside a PostgREST `or=` expression,
# so a search box containing one breaks the filter — verified: "amazon, swiggy"
# returned a 500 ("failed to parse logic tree"). Drop them from the keyword.
_SEARCH_UNSAFE = re.compile(r"[,()]+")


def _clean_search_term(raw: str, *, max_len: int = 80) -> str:
    """A merchant keyword that is safe to interpolate into a PostgREST filter."""
    return _SEARCH_UNSAFE.sub(" ", raw).strip()[:max_len].strip()


@router.get("", response_model=dict)
@router.get("/", response_model=dict, include_in_schema=False)
async def list_transactions(
    start_date: date = Query(None),
    end_date: date = Query(None),
    category_id: str = Query(None),
    merchant: str = Query(None, description="Merchant search (substring, brand-aware)"),
    merchant_exact: str = Query(None, description="Exact raw_merchant match"),
    sort: str = Query("date"),
    order: str = Query("desc"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=1000),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """List user's transactions with optional filters and sorting."""
    try:
        # count="exact" asks PostgREST for the true total in a header — reading
        # every row to count them was capped at 1000 and wrong beyond that.
        query = db.table("transactions").select("*", count="exact").eq("user_id", user_id)

        if start_date:
            query = query.gte("date", start_date.isoformat())
        if end_date:
            query = query.lte("date", end_date.isoformat())
        if category_id:
            query = query.eq("category_id", category_id)
        if merchant_exact:
            # Exact raw-merchant match — the triage drill-in works on one exact
            # merchant string and must not pull in look-alikes.
            query = query.eq("raw_merchant", merchant_exact)
        if merchant:
            # A SEARCH, because that's what the UI's search box is. It used to be an
            # exact match, so typing "Amazon" returned nothing at all (the rows are
            # "AmazonIndia", "AmazonPay", …). Brand-aware too: "dmart" finds
            # AVENUESUPERMARTSLTD, the same rule the chat already uses.
            keyword = _clean_search_term(merchant)
            if keyword:
                patterns = [f"raw_merchant.ilike.%{keyword}%"]
                # Statement strings are run together ("AmazonPay", "HungerBox"),
                # so a two-word search would otherwise never match: also try it
                # with the spaces removed.
                squashed = keyword.replace(" ", "")
                if squashed and squashed != keyword:
                    patterns.append(f"raw_merchant.ilike.%{squashed}%")
                # Brand expansion only for a single word: "amazon, swiggy" cleans
                # to "amazon  swiggy", which canonicalizes to Swiggy and would
                # surprise the user with Swiggy rows and no Amazon ones. A
                # multi-word phrase stays a literal search.
                if " " not in keyword:
                    for token in brand_tokens(canonical_merchant(keyword)):
                        patterns.append(f"raw_merchant.ilike.%{token}%")
                query = (
                    query.or_(",".join(patterns))
                    if len(patterns) > 1
                    else query.ilike("raw_merchant", f"%{keyword}%")
                )

        # Sort — whitelist the column so the param can't inject an arbitrary field.
        sort_col = sort if sort in ("date", "amount") else "date"
        descending = order != "asc"

        # Paginate
        offset = (page - 1) * limit
        response = (
            query.order(sort_col, desc=descending)
            .range(offset, offset + limit - 1)
            .execute()
        )

        total = getattr(response, "count", None)
        if total is None:
            total = len(response.data or [])
        return {
            "data": response.data,
            "total": total,
            "page": page,
            "limit": limit,
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def _build_transactions_csv(db: Client, user_id: str) -> str:
    """Render the user's transactions as CSV text (date, merchant, amount,
    category). Pure/testable; scoped to user_id."""
    rows = fetch_all(
        db.table("transactions")
        .select("date,raw_merchant,amount,categories(name)")
        .eq("user_id", user_id)
        .order("date", desc=True)
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Merchant", "Amount", "Category"])
    for r in rows:
        cat = r.get("categories")
        if isinstance(cat, list):
            cat = cat[0] if cat else None
        cat_name = cat.get("name") if isinstance(cat, dict) else ""
        writer.writerow([r.get("date", ""), r.get("raw_merchant", ""),
                         r.get("amount", ""), cat_name])
    return buf.getvalue()


@router.get("/export")
async def export_transactions(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Download all of the user's transactions as a CSV report — e.g. to show
    someone where the money went. Scoped to the caller's user_id."""
    try:
        csv_text = _build_transactions_csv(db, user_id)
        return StreamingResponse(
            iter([csv_text]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=tally-transactions.csv"},
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


def _require_usable_category(db: Client, user_id: str, category_id: str | None) -> None:
    """A category id from a request must be a built-in or the caller's own —
    the service-role key would happily file a row under another user's private
    category otherwise."""
    if not category_id:
        return
    ok = db.table("categories").select("id").eq("id", category_id).or_(
        f"user_id.is.null,user_id.eq.{user_id}"
    ).limit(1).execute().data
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")


def _owned_transaction(db: Client, user_id: str, transaction_id: str) -> dict:
    rows = db.table("transactions").select("*").eq("id", transaction_id).eq(
        "user_id", user_id).limit(1).execute().data
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return rows[0]


@router.post("")
@router.post("/", include_in_schema=False)
async def create_manual_transaction(
    request: ManualTransactionCreate,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Add a payment no statement has: rent paid in cash, a flatmate paying you
    back in cash. Marked manual, so statement dedupe never matches it."""
    import uuid

    try:
        _require_usable_category(db, user_id, request.category_id)
        payee = request.description.strip()
        category_id = request.category_id
        if request.counterparty_id:
            # Typing "Pravesh" wouldn't match the person the ontology knows as
            # "PraveshRanjanTrivedi"; filing under their canonical name does.
            cp = db.table("counterparties").select("name,default_category_id").eq(
                "id", request.counterparty_id).eq("user_id", user_id).limit(1).execute().data
            if not cp:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person not found")
            payee = cp[0]["name"]
            # Cash rent to the landlord is Rent, like every other payment to them.
            category_id = request.category_id or cp[0].get("default_category_id")
        if request.account_id:
            acc = db.table("accounts").select("id").eq("id", request.account_id).eq(
                "user_id", user_id).limit(1).execute().data
            if not acc:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

        amount = round(request.amount if request.direction == "out" else -request.amount, 2)
        row = {
            "user_id": user_id,
            "account_id": request.account_id,
            "date": request.date.isoformat(),
            "amount": amount,
            "currency": "INR",
            "raw_merchant": payee,
            "counterparty": payee,
            "category_id": category_id,
            "memo": request.note or "",
            "note": request.note,
            # A random distinguisher: two identical cash entries are two entries.
            "fingerprint": make_fingerprint(request.date, amount, payee,
                                            request.account_id or "manual",
                                            f"manual:{uuid.uuid4()}"),
            "confidence_score": 1.0,
            "is_transfer": False,
            "direction": "debit" if amount > 0 else "credit",
            "is_manual": True,
        }
        created = db.table("transactions").insert(row).execute().data or []
        return {"data": created[0] if created else row}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("manual transaction create failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.patch("/{transaction_id}")
async def edit_transaction(
    transaction_id: str,
    request: TransactionPatch,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """A note on any transaction; date/amount/payee only on manual ones (a
    statement row is what the bank said)."""
    try:
        tx = _owned_transaction(db, user_id, transaction_id)
        patch: dict = {}
        if request.note is not None:
            patch["note"] = request.note.strip() or None
        factual = [v for v in (request.date, request.amount, request.description) if v is not None]
        if factual and not tx.get("is_manual"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only payments you added by hand can have their date, amount or payee changed",
            )
        if request.date is not None:
            patch["date"] = request.date.isoformat()
        if request.amount is not None:
            sign = 1 if float(tx["amount"]) > 0 else -1
            patch["amount"] = round(sign * request.amount, 2)
        if request.description is not None and request.description.strip():
            patch["raw_merchant"] = patch["counterparty"] = request.description.strip()
        if not patch:
            return {"updated": False}
        db.table("transactions").update(patch).eq("id", transaction_id).eq(
            "user_id", user_id).execute()
        return {"updated": True, **patch}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("transaction edit failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.delete("/{transaction_id}")
async def delete_manual_transaction(
    transaction_id: str,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Only hand-added payments can be deleted; statement rows would just come
    back on the next import."""
    try:
        tx = _owned_transaction(db, user_id, transaction_id)
        if not tx.get("is_manual"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Only payments you added by hand can be deleted")
        db.table("transactions").delete().eq("id", transaction_id).eq(
            "user_id", user_id).execute()
        return {"deleted": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("transaction delete failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.patch("/{transaction_id}/category")
async def update_transaction_category(
    transaction_id: str,
    request: CategoryPatchRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Update transaction category and optionally save merchant correction."""
    try:
        # Verify transaction belongs to user
        tx_response = db.table("transactions").select("*").eq(
            "id", transaction_id
        ).eq("user_id", user_id).limit(1).execute()

        if not tx_response.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Transaction not found",
            )

        transaction = tx_response.data[0]
        _require_usable_category(db, user_id, request.category_id)

        # Update category. Scoped to the caller as well as the row id: the SELECT
        # above already proved ownership, but the service-role key bypasses RLS, so
        # an unscoped write here is one refactor away from being a hole.
        db.table("transactions").update(
            {"category_id": request.category_id}
        ).eq("id", transaction_id).eq("user_id", user_id).execute()

        # If merchant correction, save learning record. `on_conflict` matters:
        # learning_records is UNIQUE(user_id, raw_merchant), so correcting the same
        # merchant twice raised a duplicate-key error AFTER the category update had
        # already committed — a 500 with the change half-applied.
        if request.merchant_correction and transaction["raw_merchant"]:
            db.table("learning_records").upsert(
                {
                    "user_id": user_id,
                    "raw_merchant": transaction["raw_merchant"],
                    "category_id": request.category_id,
                    # 'user' is what makes this outrank the rule engine on the
                    # next import, and reclaims a merchant the machine guessed.
                    "source": "user",
                },
                on_conflict="user_id,raw_merchant",
            ).execute()

        return {"updated": True}

    except HTTPException:
        # Without this the 404 above became a 500 — every other handler in this
        # file re-raises, this one didn't.
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


@router.post("/{transaction_id}/suggest-category")
async def suggest_category(
    transaction_id: str,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Suggest a category for one transaction (AI when available, else rules).

    Does NOT apply the change — the client shows the suggestion and the user
    confirms via PATCH /{id}/category.
    """
    try:
        tx = db.table("transactions").select(
            "id,raw_merchant,memo,amount"
        ).eq("id", transaction_id).eq("user_id", user_id).limit(1).execute().data
        if not tx:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
        tx = tx[0]

        # The caller's own categories too — a system-only list meant the AI could
        # never suggest Rent, Health or Petrol, which hold a sixth of their spend.
        cats = db.table("categories").select("id,name").or_(
            f"user_id.is.null,user_id.eq.{user_id}"
        ).execute().data or []
        name_to_id = {c["name"]: c["id"] for c in cats}
        valid_names = [c["name"] for c in cats]

        merchant = tx.get("raw_merchant") or ""
        memo = tx.get("memo") or ""
        amount = float(tx.get("amount") or 0)

        # Try AI first for a smarter, explained suggestion.
        if llm_client.is_available(user_id) and valid_names:
            prompt = (
                "Pick the single best category for this transaction, strictly from "
                f"this list: {', '.join(valid_names)}.\n"
                f"Merchant: {merchant}\nMemo: {memo}\nAmount (INR): {amount}\n"
                'Respond as strict JSON: {"category": "<one from the list>", '
                '"reason": "<short why>"}.'
            )
            try:
                data = await llm_client.acomplete_json(prompt, max_tokens=200, user_id=user_id)
                cat = data.get("category") if isinstance(data, dict) else None
                if isinstance(cat, str) and cat in name_to_id:
                    return {
                        "suggested_category": cat,
                        "suggested_category_id": name_to_id[cat],
                        "confidence": 0.9,
                        "reasoning": str(data.get("reason", "")).strip() or None,
                        "source": "ai",
                    }
            except Exception as e:
                logger.warning("suggest-category AI fell back to rules: %s", e)

        # Deterministic fallback.
        category, confidence = await categorize_transaction(merchant, amount, memo, db)
        return {
            "suggested_category": category,
            "suggested_category_id": name_to_id.get(category),
            "confidence": confidence,
            "reasoning": None,
            "source": "rule",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


@router.get("/review-queue")
async def get_review_queue(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Get low-confidence transactions for user review."""
    try:
        rows = fetch_all(db.table("transactions").select("*").eq(
            "user_id", user_id
        ).lt("confidence_score", 0.5).order("confidence_score"))

        return {"data": rows, "count": len(rows)}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


def aggregate_triage(rows: list[dict], name_to_id: dict[str, str]) -> list[dict]:
    """Group needy transactions (category 'Other'/none) by raw merchant.

    Pure and DB-free so it's directly unit-testable. Returns one entry per
    merchant with count, absolute ₹ total, a sample memo, and a deterministic
    ``rule_category`` suggestion, sorted by total descending (biggest first).
    """
    groups: dict[str, dict] = {}
    for r in rows:
        cat = r.get("categories")
        if isinstance(cat, list):
            cat = cat[0] if cat else None
        cat_name = cat.get("name") if isinstance(cat, dict) else None
        merchant = r.get("raw_merchant")
        if cat_name not in (None, "Other") or not merchant:
            continue
        g = groups.setdefault(
            merchant,
            {"raw_merchant": merchant, "count": 0, "total": 0.0, "net": 0.0,
             "sample_memo": r.get("memo")},
        )
        amt = float(r.get("amount") or 0)
        g["count"] += 1
        g["total"] += abs(amt)
        g["net"] += amt   # signed: positive = spent, negative = received

    out = []
    for merchant, g in groups.items():
        hit = rule_category(merchant, g.get("sample_memo"))
        suggestion = None
        if hit and hit[0] in name_to_id:
            suggestion = {
                "category": hit[0],
                "category_id": name_to_id[hit[0]],
                "confidence": hit[1],
            }
        out.append(
            {**g, "total": round(g["total"], 2), "net": round(g["net"], 2),
             "suggestion": suggestion}
        )

    out.sort(key=lambda x: x["total"], reverse=True)
    return out


@router.get("/triage")
async def get_triage_queue(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Merchants that still need a category, grouped and ranked by ₹ impact.

    The "Other" pile is many rows but far fewer merchants, so triage works per
    *merchant*: labelling one clears all its rows. Each entry carries a cheap,
    deterministic ``rule_category`` suggestion (no LLM) that the client can
    accept in one keystroke, or upgrade to an AI suggestion on demand via
    ``POST /{id}/suggest-category``. Sorted by absolute total so the biggest
    wins come first.
    """
    try:
        cats = db.table("categories").select("id,name").or_(
            f"user_id.is.null,user_id.eq.{user_id}"
        ).execute().data or []
        name_to_id = {c["name"]: c["id"] for c in cats}

        rows = fetch_all(db.table("transactions").select(
            "raw_merchant,amount,memo,category_id,categories(name)"
        ).eq("user_id", user_id))

        out = aggregate_triage(rows, name_to_id)
        return {
            "data": out,
            "merchants": len(out),
            "total_amount": round(sum(x["total"] for x in out), 2),
        }
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


@router.post("/assign-merchant")
async def assign_merchant_category(
    request: AssignMerchantRequest,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Assign a category to **all** of the user's rows for one raw merchant.

    This is the triage bulk action: it updates every existing transaction of
    ``raw_merchant`` and records the choice in ``learning_records`` so future
    imports of the same merchant categorize for free. Single-row exceptions are
    handled afterwards via ``PATCH /{id}/category``.
    """
    try:
        # The category must be visible to this user (system or their own).
        cat = db.table("categories").select("id").or_(
            f"user_id.is.null,user_id.eq.{user_id}"
        ).eq("id", request.category_id).limit(1).execute().data
        if not cat:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Category not found",
            )

        upd = db.table("transactions").update(
            {"category_id": request.category_id, "confidence_score": 1.0}
        ).eq("user_id", user_id).eq("raw_merchant", request.raw_merchant).execute()

        db.table("learning_records").upsert(
            {
                "user_id": user_id,
                "raw_merchant": request.raw_merchant,
                "category_id": request.category_id,
                # A triage decision is the user's, so it outranks the rules on
                # every future import.
                "source": "user",
            },
            on_conflict="user_id,raw_merchant",
        ).execute()

        return {"updated": len(upd.data or [])}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )
