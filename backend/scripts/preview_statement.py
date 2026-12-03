"""Dry run: what WOULD a statement import as? Reads the file with the same parser
the upload uses and prints a summary. Never touches the database.

    python -m scripts.preview_statement path/to/statement.pdf [more files...]
    python -m scripts.preview_statement locked.pdf --ask-password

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


def _inr(x: float) -> str:
    return f"₹{x:,.0f}"


def preview(path: Path, password: str | None, samples: int) -> bool:
    data = path.read_bytes()
    print(f"\n=== {path.name}  ({len(data) / 1024:.0f} KB, looks like: {sniff_kind(data)})")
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
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--ask-password", action="store_true",
                    help="prompt for a PDF password (used for every file given)")
    ap.add_argument("--samples", type=int, default=5)
    args = ap.parse_args(argv)
    password = getpass.getpass("PDF password: ") if args.ask_password else None
    ok = [preview(f, password, args.samples) for f in args.files]
    print(f"\n{sum(ok)}/{len(ok)} readable")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
