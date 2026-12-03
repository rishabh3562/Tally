"""File upload and processing API routes."""

import asyncio
import hashlib
import logging
import time
from typing import Optional
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, status
from supabase import Client
from uuid import uuid4
from app.core.database import get_supabase, get_supabase_client
from app.core.auth import get_current_user
from app.core.paging import fetch_all
from app.core.config import get_settings
from app.schemas.uploads import UploadResponse, JobStatusOut
from app.services.parser import StatementError, parse_statement, sniff_kind
from app.services import pdf_unlock
from app.services import reconcile
from app.services.categorizer import load_user_overrides, resolve_category
from app.services.deduplicator import fingerprint
from app.services.storage import archive_statement

logger = logging.getLogger("tally.ingestion")

router = APIRouter(prefix="/api", tags=["uploads"])

# Columns added by migration 001. If the DB hasn't been migrated yet, inserts
# with these keys fail; we strip them and retry so ingestion still works.
_EXTENDED_TX_KEYS = (
    "counterparty", "direction", "upi_transaction_id", "txn_time",
    "funding_source", "source_job_id", "source_file_path", "group_id",
)


def _insert_transactions(db: Client, rows: list[dict]) -> None:
    """Bulk-insert a chunk, retrying without migration-001 columns if needed.

    Raises on a genuine failure so the caller can fall back to row-by-row and
    record which rows failed.
    """
    try:
        db.table("transactions").insert(rows).execute()
    except Exception as e:
        msg = str(e).lower()
        # Precise PostgREST "column doesn't exist" signal — NOT a generic error
        # containing the word "column" (which could be a real constraint error
        # we must not mask by silently dropping fields).
        if "schema cache" in msg or "could not find" in msg:
            stripped = [
                {k: v for k, v in row.items() if k not in _EXTENDED_TX_KEYS}
                for row in rows
            ]
            db.table("transactions").insert(stripped).execute()
            logger.warning(
                "transactions extended columns missing — run migration 001 to "
                "capture UPI id / direction / provenance. Inserted base fields only."
            )
            return
        raise


def _update_job(db: Client, job_id: str, **fields) -> None:
    """Update a processing_jobs row, tolerating a missing `stats` column.

    `stats` is added by a migration (see database_schema.sql). If the column
    isn't there yet, retry without it so job tracking still works.
    """
    try:
        db.table("processing_jobs").update(fields).eq("id", job_id).execute()
    except Exception as e:
        if "stats" in fields:
            fields.pop("stats", None)
            try:
                db.table("processing_jobs").update(fields).eq("id", job_id).execute()
                logger.warning(
                    "processing_jobs.stats column missing — run the migration in "
                    "database_schema.sql to capture per-job metrics"
                )
                return
            except Exception as e2:
                e = e2
        logger.error(f"job {job_id}: failed to update status: {e}")


@router.post("/upload-statement", response_model=UploadResponse)
async def upload_statement(
    file: UploadFile,
    account_id: str = Form(...),
    bank_code: str = Form(default="HDFC"),
    # Only for a locked PDF. Held in memory for this one parse — never logged,
    # stored, or put in the job row.
    password: Optional[str] = Form(default=None),
    # Keep a typed password (encrypted, with the saved details) for next time.
    remember_password: bool = Form(default=False),
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
    settings: object = Depends(get_settings),
):
    """
    Upload a bank statement and start processing.

    Args:
        file: Statement file (PDF, CSV, XLSX)
        account_id: Target account UUID
        bank_code: Bank code for parsing (HDFC, ICICI, SBI, etc.)
        user_id: User UUID from token
        db: Supabase client
        settings: App settings

    Returns:
        Job ID and status
    """
    # Validate file extension
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid filename",
        )

    ext = file.filename.rsplit(".", 1)[-1].lower()
    if ext not in settings.allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type. Allowed: {settings.allowed_file_types}",
        )

    # `account_id` arrives from a form field, so it MUST be proved to belong to the
    # caller before anything is read or written with it. Without this check it was
    # both an existence oracle over another user's transactions (the dedup
    # fingerprint read below is keyed on account_id) and a way to write rows into
    # someone else's account.
    try:
        owned = db.table("accounts").select("id").eq(
            "id", account_id
        ).eq("user_id", user_id).limit(1).execute().data
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not verify account: {e}",
        )
    if not owned:
        # 404, not 403: don't confirm that someone else's account id exists.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )

    # Read file
    try:
        file_bytes = await file.read()
        file_hash = hashlib.sha256(file_bytes).hexdigest()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to read file: {str(e)}",
        )

    # Check if already processed
    try:
        existing = db.table("processing_jobs").select("id").eq(
            "file_hash", file_hash
        ).eq("user_id", user_id).eq("status", "done").limit(1).execute()

        if existing.data:
            return UploadResponse(
                job_id=existing.data[0]["id"],
                status="done",
                message="File already processed",
            )
    except Exception:
        pass

    # Create job record
    job_id = str(uuid4())
    try:
        db.table("processing_jobs").insert({
            "id": job_id,
            "user_id": user_id,
            "file_hash": file_hash,
            "status": "queued",
        }).execute()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create job: {str(e)}",
        )

    # Fire off deterministic ingestion in the background. We use a fresh Supabase
    # client (not the request-scoped `db`) because the request context is gone by
    # the time this task runs.
    asyncio.create_task(
        _run_ingestion(job_id, user_id, account_id, ext, bank_code, file_bytes,
                       password=password or None, remember_password=remember_password)
    )

    return UploadResponse(
        job_id=job_id,
        status="queued",
        message="Processing started",
    )


async def _run_ingestion(
    job_id: str,
    user_id: str,
    account_id: str,
    ext: str,
    bank_code: str,
    file_bytes: bytes,
    password: Optional[str] = None,
    remember_password: bool = False,
) -> None:
    """Parse, dedup, categorize and store a statement — with logging + metrics.

    Every stage is logged and counted; the counts are written back to the job's
    `stats` so the UI can show exactly what happened (and why nothing was
    imported, when that's the case).
    """
    started = time.monotonic()
    db = get_supabase_client()
    stats: dict = {
        "parser": None,
        "parsed": 0,
        "duplicates_skipped": 0,
        "cross_source_duplicates": 0,
        "combined_with_other_statement": 0,
        "ref_collisions": 0,
        "possible_unmatched_duplicates": 0,
        "inserted": 0,
        "failed": 0,
        "debit_count": 0,
        "debit_total": 0.0,
        "credit_count": 0,
        "credit_total": 0.0,
        "categories": {},
        "errors": [],
    }

    def finish(status_value: str, message: str, error: str | None = None):
        stats["duration_ms"] = int((time.monotonic() - started) * 1000)
        stats["message"] = message
        _update_job(
            db, job_id,
            status=status_value,
            error=error,
            stats=stats,
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        logger.info(f"job {job_id}: {status_value.upper()} — {message} | {stats}")

    try:
        _update_job(db, job_id, status="processing")

        # A locked PDF: try the password typed and the user's saved details, and
        # carry on with an UNLOCKED copy (that's also what gets archived, so it
        # never needs a password again). Neither details nor passwords are logged.
        if sniff_kind(file_bytes) == "pdf" and pdf_unlock.is_locked(file_bytes):
            from app.api.pdf_unlock import unlock_for_user
            typed = bool(password)
            got = await unlock_for_user(db, user_id, file_bytes, typed=password,
                                        remember=remember_password)
            password = None
            if not got:
                finish("failed",
                       ("That password didn't open the PDF, and none of your saved details did. "
                        "Check the bank's email for the exact format." if typed else
                        "This PDF is password-protected and none of your saved details opened "
                        "it. Type the password below, or add the format from the bank's email "
                        "on the PDF passwords page."),
                       error="wrong_password" if typed else "password_required")
                return
            file_bytes, label = got
            stats["unlocked_with"] = "the password you typed" if label == "typed" else label

        # Archive the original file first (best-effort provenance / reprocess).
        source_file_path = archive_statement(db, user_id, job_id, ext, file_bytes)
        stats["source_file_path"] = source_file_path

        logger.info(f"job {job_id}: parsing {ext} (bank_code={bank_code})")

        # 1) Parse (deterministic). Routed by what the file IS, not its name.
        try:
            raw_txs, stats["parser"] = parse_statement(file_bytes, bank_code, password=password)
        except StatementError as e:
            finish("failed", str(e), error=e.code)
            return
        finally:
            password = None
        stats["parsed"] = len(raw_txs)
        logger.info(f"job {job_id}: parsed {len(raw_txs)} transactions")

        if not raw_txs:
            finish(
                "failed",
                "No transactions found. The statement format wasn't recognised — "
                "check the file and bank selection.",
                error="no_transactions_parsed",
            )
            return

        # 2) Deduplicate against what's already stored for this account.
        # Scoped to the caller as well as the account: the service-role key
        # bypasses RLS, so account_id alone would let this read (and reveal, via
        # the duplicates_skipped stat) another user's fingerprints.
        existing = fetch_all(db.table("transactions").select("fingerprint").eq(
            "user_id", user_id
        ).eq("account_id", account_id))
        existing_fps = {r["fingerprint"] for r in existing if r.get("fingerprint")}

        # 2b) One UPI payment appears in BOTH the Google Pay statement and the
        # bank statement, under different payee spellings and possibly different
        # accounts. Its UPI reference is what they share, so a reference already
        # stored anywhere for this user means "already imported". The pairing of
        # spellings is kept to teach the ontology they're the same person.
        #
        # A shared reference alone is NOT proof: a reversal/refund reuses the
        # original's reference, and a mis-read reference would silently swallow a
        # real payment. So it's the same payment only if the amount, the direction
        # and the date (within 2 days) agree too.
        prior = fetch_all(db.table("transactions").select(
            "id,account_id,upi_transaction_id,raw_merchant,counterparty,amount,date,memo,"
            "txn_time,funding_source,direction,category_id,confidence_score,is_manual,"
            "fingerprint"
        ).eq("user_id", user_id))
        known_upi: dict[str, list[dict]] = {}
        by_amount: dict[float, list[str]] = {}
        for r in prior:
            if r.get("upi_transaction_id"):
                known_upi.setdefault(r["upi_transaction_id"], []).append(r)
            by_amount.setdefault(round(float(r.get("amount") or 0), 2), []).append(
                str(r.get("date") or "")[:10])
        same_party: list[tuple] = []
        # This account's stored rows by fingerprint: a fingerprint hit from the
        # OTHER kind of statement (GPay and bank filed under one account, same
        # spelling and day) is still one payment to combine, not a re-upload.
        row_by_fp = {r["fingerprint"]: r for r in prior
                     if r.get("fingerprint") and r.get("account_id") == account_id}

        def _same_payment(tx: dict, r: dict) -> bool:
            try:
                gap = abs((tx["date"] - datetime.fromisoformat(str(r["date"])[:10]).date()).days)
            except (TypeError, ValueError):
                return False
            return round(float(r.get("amount") or 0), 2) == round(float(tx["amount"]), 2) and gap <= 2

        # 3) Categorize + insert
        #
        # What the user has already corrected by hand, loaded ONCE for the whole
        # job and applied ahead of the rules. Without this, an import silently
        # contradicted decisions they'd already made (they had corrected
        # SWIGGYINSTAMART to Food & Dining, KHELOMORE… to Health and REDBUS to
        # Transport; the rule engine said Groceries, Entertainment and Travel).
        overrides = load_user_overrides(db, user_id)
        if overrides:
            logger.info("job %s: applying %d user category overrides", job_id, len(overrides))

        category_id_cache: dict[str, str | None] = {}
        category_name_cache: dict[str, str] = {}

        def category_name_by_id(_db, category_id: str | None) -> str:
            """Label for an override's category id, for the job's stats only."""
            if not category_id:
                return "Other"
            if category_id in category_name_cache:
                return category_name_cache[category_id]
            name = "Other"
            try:
                res = _db.table("categories").select("name").eq(
                    "id", category_id
                ).limit(1).execute()
                if res.data:
                    name = res.data[0]["name"]
            except Exception as e:
                logger.warning(f"job {job_id}: category name lookup failed: {e}")
            category_name_cache[category_id] = name
            return name

        def resolve_category_id(name: str) -> str | None:
            if name in category_id_cache:
                return category_id_cache[name]
            cid = None
            try:
                res = db.table("categories").select("id").eq("name", name).is_(
                    "user_id", "null"
                ).limit(1).execute()
                if res.data:
                    cid = res.data[0]["id"]
                else:
                    ins = db.table("categories").insert(
                        {"name": name, "user_id": None}
                    ).execute()
                    if ins.data:
                        cid = ins.data[0]["id"]
            except Exception as e:
                logger.warning(f"job {job_id}: category resolve failed for '{name}': {e}")
            category_id_cache[name] = cid
            return cid

        # Categorization is deterministic per merchant string, so memoize it to
        # avoid ~1 DB lookup per transaction (513 -> ~unique-merchant count).
        # Cached value is (category_id | None, category_name | None, confidence):
        # an override gives an ID directly, which matters because resolve_category_id
        # is system-only and CREATES a category it can't find — resolving an override
        # for the user's own "Health" by name would mint a phantom system "Health"
        # and split that money across two identical-looking categories.
        merchant_category_cache: dict[str, tuple[str | None, str | None, float]] = {}
        rows: list[dict] = []

        def categorize(merchant: str, memo: str | None) -> tuple[str | None, str | None, float]:
            if merchant not in merchant_category_cache:
                cat_id, cat_name, confidence = resolve_category(merchant, memo, overrides)
                if cat_id is None:
                    # A rule hit (by name) or nothing at all -> "Other".
                    cat_name = cat_name or "Other"
                    confidence = confidence or 0.5
                    cat_id = resolve_category_id(cat_name)
                merchant_category_cache[merchant] = (cat_id, cat_name, confidence)
            return merchant_category_cache[merchant]

        def combine_into(match: dict, tx: dict) -> None:
            """Same payment from the other kind of statement: fold it into the
            stored row so the result doesn't depend on which file came first."""
            updates = reconcile.combine(match, tx, account_id)
            if not updates:
                return
            app_name, bank_name = reconcile.app_and_bank_names(match, tx)
            app_row, bank_row = ((match, tx) if reconcile.source_of(match) == reconcile.APP
                                 else (tx, match))
            cat = reconcile.pick_category(
                match,
                categorize(app_name, app_row.get("memo")),
                categorize(bank_name, bank_row.get("memo")))
            if cat and (cat[0] != match.get("category_id")):
                updates.update(category_id=cat[0], confidence_score=cat[1])
            # Rollback record: what these fields were before (kept in the job's stats).
            stats.setdefault("combined_undo", []).append(
                {"id": match["id"], **{k: match.get(k) for k in updates}})
            try:
                db.table("transactions").update(updates).eq("id", match["id"]).eq(
                    "user_id", user_id).execute()
            except Exception as e:
                logger.warning(f"job {job_id}: combine failed for {match['id']}: {e}")
                return
            match.update(updates)
            stats["combined_with_other_statement"] += 1

        for tx in raw_txs:
            # Prefer the first-class UPI transaction id as the distinguishing
            # token so genuine same-day / same-amount payments aren't collapsed;
            # fall back to the memo for non-UPI statements.
            distinguisher = (
                tx.get("upi_transaction_id") or tx.get("bank_ref") or tx.get("memo", "")
            )
            fp = fingerprint(
                tx["date"], tx["amount"], tx["raw_merchant"], account_id,
                distinguisher,
            )
            if fp in existing_fps:
                same = row_by_fp.get(fp)
                if same and same.get("id") and reconcile.source_of(same) not in (
                        reconcile.source_of(tx), reconcile.BOTH):
                    # The other kind of statement, filed under the same account.
                    stats["cross_source_duplicates"] += 1
                    combine_into(same, tx)
                    continue
                # The same statement (or an overlapping one) uploaded again.
                stats["duplicates_skipped"] += 1
                continue

            upi_ref = tx.get("upi_transaction_id")
            if upi_ref and upi_ref in known_upi:
                match = next((r for r in known_upi[upi_ref] if _same_payment(tx, r)), None)
                if match:
                    # Same payment, other statement (GPay vs bank): one row, the
                    # best of both, whichever arrived first.
                    stats["cross_source_duplicates"] += 1
                    known_raw = match.get("raw_merchant")
                    cross = reconcile.source_of(match) != reconcile.source_of(tx)
                    app_name = reconcile.app_and_bank_names(match, tx)[0] if cross else None
                    if match.get("id"):
                        combine_into(match, tx)
                    if known_raw and known_raw != tx["raw_merchant"]:
                        # (known spelling, new spelling, the app's name to show)
                        same_party.append((known_raw, tx["raw_merchant"], app_name))
                    continue
                stats["ref_collisions"] += 1     # e.g. a reversal: keep it
            elif abs(float(tx["amount"])) >= 100:
                # No reference match (or no reference at all). If an earlier import
                # has the same amount within a day, it MAY be the same payment —
                # surfaced in the job summary, never auto-skipped.
                d = tx["date"]
                near = {(d + timedelta(days=k)).isoformat() for k in (-1, 0, 1)}
                if near & set(by_amount.get(round(float(tx["amount"]), 2), [])):
                    stats["possible_unmatched_duplicates"] += 1
            if upi_ref:
                known_upi.setdefault(upi_ref, []).append({
                    "raw_merchant": tx["raw_merchant"], "amount": tx["amount"],
                    "date": tx["date"].isoformat() if hasattr(tx["date"], "isoformat") else tx["date"],
                    "memo": tx.get("memo"), "source": tx.get("source"),
                })                                       # no id yet: never combined
            existing_fps.add(fp)

            # Track debit/credit split for the summary.
            if tx["amount"] < 0:
                stats["credit_count"] += 1
                stats["credit_total"] += -tx["amount"]
            else:
                stats["debit_count"] += 1
                stats["debit_total"] += tx["amount"]

            merchant = tx["raw_merchant"]
            cat_id, cat_name, confidence = categorize(merchant, tx.get("memo"))
            # An override is counted under the label the user picked, not a name we
            # guessed, so the job summary reflects what actually landed.
            label = cat_name or category_name_by_id(db, cat_id)
            stats["categories"][label] = stats["categories"].get(label, 0) + 1

            rows.append({
                "user_id": user_id,
                "account_id": account_id,
                "date": tx["date"].isoformat() if hasattr(tx["date"], "isoformat") else tx["date"],
                "amount": tx["amount"],
                "currency": tx.get("currency", "INR"),
                "raw_merchant": merchant,
                "counterparty": tx.get("counterparty") or merchant,
                "category_id": cat_id,
                "memo": tx.get("memo", ""),
                "fingerprint": fp,
                "confidence_score": confidence,
                "is_transfer": False,
                "direction": tx.get("direction"),
                "upi_transaction_id": tx.get("upi_transaction_id"),
                "txn_time": tx.get("txn_time"),
                "funding_source": tx.get("funding_source"),
                "source_job_id": job_id,
                "source_file_path": source_file_path,
            })

        # Bulk insert in chunks (previously 1 round-trip per row -> hundreds).
        CHUNK = 100
        for start in range(0, len(rows), CHUNK):
            chunk = rows[start:start + CHUNK]
            try:
                _insert_transactions(db, chunk)
                stats["inserted"] += len(chunk)
                logger.info(f"job {job_id}: inserted {stats['inserted']}/{len(rows)}")
            except Exception:
                # One bad row shouldn't lose the whole chunk — retry row-by-row
                # and record which ones actually failed.
                for row in chunk:
                    try:
                        _insert_transactions(db, [row])
                        stats["inserted"] += 1
                    except Exception as row_err:
                        stats["failed"] += 1
                        if len(stats["errors"]) < 5:
                            stats["errors"].append(
                                f"{row['raw_merchant']} on {row['date']}: {row_err}"
                            )

        finish(
            "done",
            f"Imported {stats['inserted']} of {stats['parsed']} transactions "
            f"({stats['duplicates_skipped']} duplicates skipped, "
            f"{stats['cross_source_duplicates']} already imported from another statement"
            + (f" — {stats['combined_with_other_statement']} of those combined into one row "
               f"with the best of both" if stats["combined_with_other_statement"] else "")
            + f", {stats['failed']} failed)."
            + (f" {stats['possible_unmatched_duplicates']} look like payments already imported "
               f"from another statement (same amount, same day) but their references didn't "
               f"match — worth a look before trusting totals."
               if stats["possible_unmatched_duplicates"] else ""),
        )

        # Keep the ontology current: new payees become counterparties and new
        # evidence refreshes suggestions (never a confirmed decision). Runs AFTER
        # the job is marked done — a first sync can take ~25s and the user's
        # import is already complete. Best-effort: a DB without migration 007
        # just skips it.
        if same_party:
            # Link spellings BEFORE the sync, so the bank's other payments to the
            # same person join their existing counterparty instead of a new one.
            try:
                from app.services.ontology import link_spellings
                logger.info(f"job {job_id}: spellings linked {link_spellings(db, user_id, same_party)}")
            except Exception as e:
                logger.warning(f"job {job_id}: spelling link skipped: {e}")
        if stats["inserted"] or stats["combined_with_other_statement"]:
            try:
                from app.services.ontology import sync_counterparties
                result = sync_counterparties(db, user_id)
                logger.info(f"job {job_id}: counterparties synced {result}")
            except Exception as e:
                logger.warning(f"job {job_id}: counterparty sync skipped: {e}")
            # Then look for anything abnormal in the fresh data. Quiet by design:
            # only the recent window, a few visible at most, never re-raised.
            try:
                from app.services.alerts import scan_alerts
                logger.info(f"job {job_id}: alerts {scan_alerts(db, user_id)}")
            except Exception as e:
                logger.warning(f"job {job_id}: alert scan skipped: {e}")

    except Exception as e:
        logger.exception(f"job {job_id}: ingestion crashed")
        finish("failed", f"Processing error: {e}", error=str(e))


@router.get("/jobs", response_model=list[JobStatusOut])
async def list_jobs(
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """List the current user's processing jobs, newest first."""
    try:
        response = db.table("processing_jobs").select("*").eq(
            "user_id", user_id
        ).order("created_at", desc=True).limit(100).execute()

        out: list[JobStatusOut] = []
        for job in response.data or []:
            job_stats = job.get("stats") or {}
            out.append(JobStatusOut(
                job_id=job["id"],
                status=job["status"],
                error=job.get("error"),
                message=job_stats.get("message"),
                stats=job_stats or None,
                created_at=job["created_at"],
                finished_at=job.get("finished_at"),
            ))
        return out
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


@router.get("/jobs/{job_id}/transactions")
async def get_job_transactions(
    job_id: str,
    limit: int = 50,
    offset: int = 0,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Transactions imported by a specific job (correlation via source_job_id)."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    try:
        resp = db.table("transactions").select(
            "id,date,amount,currency,raw_merchant,memo,upi_transaction_id,"
            "direction,categories(name)",
            count="exact",
        ).eq("source_job_id", job_id).eq("user_id", user_id).order(
            "date", desc=True
        ).range(offset, offset + limit - 1).execute()

        items = []
        for r in resp.data or []:
            cat = r.get("categories")
            if isinstance(cat, list):  # tolerate list-shaped embed just in case
                cat = cat[0] if cat else None
            items.append({
                "id": r["id"],
                "date": r["date"],
                "amount": r["amount"],
                "currency": r.get("currency", "INR"),
                "raw_merchant": r.get("raw_merchant"),
                "memo": r.get("memo"),
                "category": cat.get("name") if isinstance(cat, dict) else None,
                "upi_transaction_id": r.get("upi_transaction_id"),
                "direction": r.get("direction"),
            })
        return {"total": resp.count or len(items), "items": items}
    except Exception as e:
        # Most likely cause pre-migration: source_job_id column doesn't exist.
        logger.warning(f"job {job_id}: transactions query failed: {e}")
        return {"total": 0, "items": []}


@router.get("/jobs/{job_id}", response_model=JobStatusOut)
async def get_job_status(
    job_id: str,
    user_id: str = Depends(get_current_user),
    db: Client = Depends(get_supabase),
):
    """Get status of a processing job."""
    try:
        response = db.table("processing_jobs").select("*").eq(
            "id", job_id
        ).eq("user_id", user_id).limit(1).execute()

        if not response.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Job not found",
            )

        job = response.data[0]
        job_stats = job.get("stats") or {}
        return JobStatusOut(
            job_id=job["id"],
            status=job["status"],
            error=job.get("error"),
            message=job_stats.get("message"),
            stats=job_stats or None,
            created_at=job["created_at"],
            finished_at=job.get("finished_at"),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )
