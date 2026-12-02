"""Re-categorise "Other"/uncategorised rows with the deterministic layers only.

Uses `resolve_category`: the user's own corrections first, then brand tokens and
regex. No LLM — the rows the rules can't place are mostly people's names, and a
model guessing a category from a person's name is inventing it. Rows that
already carry a real category are never touched. Dry run unless --apply.

    PYTHONIOENCODING=utf-8 python scripts/recategorize_rules_only.py [--apply]
"""

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import get_supabase_client  # noqa: E402
from app.services.categorizer import load_user_overrides, resolve_category  # noqa: E402
from app.services.merchant import BRAND_NAMES, canonical_merchant  # noqa: E402


def main(apply: bool) -> None:
    db = get_supabase_client()
    user_ids = {r["user_id"] for r in db.table("transactions").select("user_id").execute().data}
    for user_id in user_ids:
        cats = db.table("categories").select("id,name").or_(
            f"user_id.is.null,user_id.eq.{user_id}").execute().data or []
        name_to_id = {c["name"]: c["id"] for c in cats}
        id_to_name = {c["id"]: c["name"] for c in cats}
        other_id = name_to_id.get("Other")
        overrides = load_user_overrides(db, user_id)
        # Brands the user has corrected under SOME variant string. A rule hit on a
        # different variant of the same brand would contradict them (they filed
        # KHELOMORESPORTS… under Health; the rule says KHELOMORE is Entertainment),
        # so when the two disagree the row is left for the user rather than guessed.
        user_brand_cats: dict[str, set] = {}
        for key, cid in overrides.items():
            brand = canonical_merchant(key)
            if brand in BRAND_NAMES:
                user_brand_cats.setdefault(brand, set()).add(cid)

        rows = db.table("transactions").select(
            "id,raw_merchant,memo,category_id").eq("user_id", user_id).execute().data or []
        plan = []
        for r in rows:
            if r["category_id"] not in (None, other_id):
                continue
            cat_id, cat_name, conf = resolve_category(r["raw_merchant"], r["memo"], overrides)
            rule_id = name_to_id.get(cat_name or "")
            user_cats = user_brand_cats.get(canonical_merchant(r["raw_merchant"]))
            if not cat_id and user_cats and user_cats != {rule_id}:
                continue
            cat_id = cat_id or name_to_id.get(cat_name or "")
            if cat_id and cat_id != other_id:
                plan.append((r["id"], cat_id, conf))

        print(f"user …{user_id[-4:]}: {len(plan)} rows to recategorise:",
              dict(Counter(id_to_name[c] for _, c, _ in plan)))
        if apply:
            for tx_id, cat_id, conf in plan:
                db.table("transactions").update(
                    {"category_id": cat_id, "confidence_score": conf}).eq("id", tx_id).execute()
            print("  applied")
    if not apply:
        print("dry run — pass --apply to write")


if __name__ == "__main__":
    main("--apply" in sys.argv)
