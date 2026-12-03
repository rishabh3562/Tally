"""Dry run: what WOULD a statement import as? Reads the file with the same parser
the upload uses and prints a summary. Never touches the database.

    python -m scripts.preview_statement path/to/statement.pdf [more files...]
    python -m scripts.preview_statement locked.pdf --ask-password
    python -m scripts.preview_statement bank.xls --against-db   # + how it meets stored data

Run from backend/. For a locked PDF, --ask-password prompts without echoing (the
password is not taken as an argument, so it stays out of shell history).
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections import Counter
from pathlib import Path

from app.services.parser import StatementError, parse_statement, sniff_kind
from app.services import reconcile


def _inr(x: float) -> str:
    return f"₹{x:,.0f}"


def against_db(txs: list[dict]) -> None:
    """Read-only: how this file's UPI payments meet what is already stored, using
    the same test the import uses (ref AND amount AND date within 2 days)."""
    import datetime as dt
    from app.core.database import get_supabase_client
    db = get_supabase_client()
    refs = sorted({t["upi_transaction_id"] for t in txs if t.get("upi_transaction_id")})
    stored: dict[str, list[dict]] = {}
    for i in range(0, len(refs), 200):
        for r in db.table("transactions").select(
                "upi_transaction_id,amount,date,memo,is_manual").in_(
                "upi_transaction_id", refs[i:i + 200]).execute().data or []:
            stored.setdefault(r["upi_transaction_id"], []).append(r)
    c = Counter()
    for t in txs:
        ref = t.get("upi_transaction_id")
        if not ref:
            c["no UPI ref (new, unless a same-day same-amount row exists)"] += 1
            continue
        hit = None
        for r in stored.get(ref, []):
            gap = abs((t["date"] - dt.date.fromisoformat(str(r["date"])[:10])).days)
            if round(float(r["amount"]), 2) == round(float(t["amount"]), 2) and gap <= 2:
                hit = r
                break
        if hit is None:
            c["ref seen but amount/date differ (kept: e.g. a reversal)" if ref in stored
              else "new"] += 1
        elif reconcile.source_of(hit) in (reconcile.source_of(t), reconcile.BOTH):
            c["already imported (skipped)"] += 1
        else:
            c["same payment from the other statement (combined)"] += 1
    print("  against stored data: " + "; ".join(f"{k}: {v}" for k, v in c.most_common()))
    if refs and not stored:
        print("  NOTE: none of this file's UPI refs are stored yet. If the other statement for\n"
              "  these dates IS already imported, its refs don't match this file's — tell me\n"
              "  before uploading, or the same payments would be counted twice.")


def _unlock_with_saved(data: bytes):
    """Read-only: try the owner's saved PDF-password details (nothing is learned)."""
    try:
        from app.core.config import get_settings
        from app.core.database import get_supabase_client
        from app.services import pdf_unlock
        db = get_supabase_client()
        for uid in sorted(get_settings().llm_owner_ids):
            profile, learned = pdf_unlock.load(db, uid)
            got = pdf_unlock.unlock(data, pdf_unlock.candidates(profile, learned))
            if got:
                return got
    except Exception as e:                      # noqa: BLE001
        print(f"  (saved details unavailable: {type(e).__name__})")
    return None


def preview(path: Path, password: str | None, samples: int, check_db: bool = False) -> bool:
    data = path.read_bytes()
    print(f"\n=== {path.name}  ({len(data) / 1024:.0f} KB, looks like: {sniff_kind(data)})")
    if sniff_kind(data) == "pdf" and not password:
        from app.services import pdf_unlock
        if pdf_unlock.is_locked(data):
            got = _unlock_with_saved(data)
            if got:
                data, how = got
                print(f"  locked — opened with your saved details ({how})")
    try:
        txs, label = parse_statement(data, "AUTO", password=password)
    except StatementError as e:
        print(f"  CANNOT READ [{e.code}]: {e}")
        return False
    except Exception as e:                      # noqa: BLE001 - show, don't crash the batch
        print(f"  CANNOT READ [error]: {e}")
        return False
    if not txs:
        print("  0 transactions — format not recognised. Send this file over so a reader "
              "can be added (or export the same statement as Excel/CSV).")
        return False

    dates = sorted(str(t["date"])[:10] for t in txs)
    out = [t for t in txs if t["amount"] > 0]
    inn = [t for t in txs if t["amount"] < 0]
    with_ref = sum(1 for t in txs if t.get("upi_transaction_id"))
    no_payee = sum(1 for t in txs if not (t.get("raw_merchant") or "").strip())
    by_month = Counter(d[:7] for d in dates)
    print(f"  reader: {label}   rows: {len(txs)}   {dates[0]} → {dates[-1]}")
    print(f"  money out: {_inr(sum(t['amount'] for t in out))} ({len(out)})   "
          f"money in: {_inr(-sum(t['amount'] for t in inn))} ({len(inn)})")
    print(f"  per month: " + ", ".join(f"{m} {n}" for m, n in sorted(by_month.items())))
    print(f"  with UPI ref (cross-source dedupe works): {with_ref}/{len(txs)}"
          + (f"   rows with no payee: {no_payee}" if no_payee else ""))
    step = max(1, len(txs) // max(samples, 1))
    for t in txs[::step][:samples]:
        print(f"    {str(t['date'])[:10]}  {t['amount']:>10,.2f}  {(t.get('raw_merchant') or '')[:40]}")
    if check_db:
        try:
            against_db(txs)
        except Exception as e:                  # noqa: BLE001
            print(f"  (couldn't compare with stored data: {e})")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--ask-password", action="store_true",
                    help="prompt for a PDF password (used for every file given)")
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--against-db", action="store_true",
                    help="also compare with stored transactions (read-only)")
    args = ap.parse_args(argv)
    password = getpass.getpass("PDF password: ") if args.ask_password else None
    ok = [preview(f, password, args.samples, args.against_db) for f in args.files]
    print(f"\n{sum(ok)}/{len(ok)} readable")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
