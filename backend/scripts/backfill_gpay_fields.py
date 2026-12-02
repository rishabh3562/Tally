"""Backfill direction / counterparty / upi_transaction_id / funding_source from memos.

Rows imported before migration 001 had those columns stripped on insert, but the
memo kept every one of them. This fills ONLY columns that are NULL, never touches
amount/date/fingerprint, and is a dry run unless --apply is passed.

    PYTHONIOENCODING=utf-8 python scripts/backfill_gpay_fields.py [--apply]
"""

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import get_supabase_client  # noqa: E402
from app.services.parser import fields_from_gpay_memo  # noqa: E402

FIELDS = ("direction", "counterparty", "upi_transaction_id", "funding_source")


def main(apply: bool) -> None:
    db = get_supabase_client()
    rows, start = [], 0
    while True:
        chunk = db.table("transactions").select("id,memo," + ",".join(FIELDS)).range(
            start, start + 999).execute().data or []
        rows += chunk
        if len(chunk) < 1000:
            break
        start += 1000

    filled = Counter()
    updates = []
    for r in rows:
        parsed = fields_from_gpay_memo(r.get("memo"))
        if not parsed:
            continue
        patch = {k: v for k, v in parsed.items() if v is not None and r.get(k) is None}
        if patch:
            filled.update(patch.keys())
            updates.append((r["id"], patch))

    print(f"{len(rows)} rows scanned, {len(updates)} to update; per field: {dict(filled)}")
    if not apply:
        print("dry run — pass --apply to write")
        return
    for tx_id, patch in updates:
        db.table("transactions").update(patch).eq("id", tx_id).execute()
    print(f"applied {len(updates)} updates")


if __name__ == "__main__":
    main("--apply" in sys.argv)
