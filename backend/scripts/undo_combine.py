"""Roll back the rows an import COMBINED with the other statement.

When a statement's payment matches one already stored from the other kind of
statement, the import updates the stored row in place and records each changed
field's previous value in the job's ``stats.combined_undo``. This puts them back.

    python -m scripts.undo_combine JOB_ID            # dry run: shows what would change
    python -m scripts.undo_combine JOB_ID --apply    # writes it

Run from backend/. Rows the import INSERTED are not touched (they carry the
job's id in ``source_job_id``), nor are people it renamed or spellings it
linked (fix those on the People page). Only the job's own user's rows change.
"""

from __future__ import annotations

import argparse
import sys

from app.core.database import get_supabase_client


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("job_id")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    db = get_supabase_client()
    jobs = db.table("processing_jobs").select("id,user_id,stats").eq("id", args.job_id).execute().data
    if not jobs:
        print("No such job.")
        return 1
    job = jobs[0]
    undo = (job.get("stats") or {}).get("combined_undo") or []
    if not undo:
        print("This job combined nothing — nothing to undo.")
        return 0
    print(f"{len(undo)} combined row(s) in job {args.job_id}:")
    for u in undo[:10]:
        fields = ", ".join(k for k in u if k != "id")
        print(f"  {u['id']}: restore {fields}")
    if len(undo) > 10:
        print(f"  … and {len(undo) - 10} more")
    if not args.apply:
        print("\nDry run. Re-run with --apply to restore them.")
        return 0
    done = 0
    for u in undo:
        values = {k: v for k, v in u.items() if k != "id"}
        db.table("transactions").update(values).eq("id", u["id"]).eq(
            "user_id", job["user_id"]).execute()
        done += 1
    print(f"Restored {done} row(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
