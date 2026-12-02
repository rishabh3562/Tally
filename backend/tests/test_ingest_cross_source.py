"""A bank statement uploaded on top of Google Pay data: the same payment must not
be counted twice, money in must be kept, and the bank's spelling of a known
person must land on that person (and their confirmed category)."""

import pytest

from app.api import uploads
from tests.test_counterparties_isolation import _FakeDB

BANK_CSV = b"""Account Name : X
Statement Period : 01/07/2026 to 31/07/2026

Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
03/07/26,UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-RENT,0000612345678901,03/07/26,"10,500.00",,"40,000.00"
04/07/26,NEFT DR-SBIN0001234-SATHISH REDDY-RENT JULY-N1234,N1234,04/07/26,"10,500.00",,"29,500.00"
12/07/26,UPI-PRAVESH RANJAN-PRAVESH@YBL-YESB0000001-612345678902-RENT SHARE,0000612345678902,12/07/26,,"10,500.00","40,000.00"
15/07/26,UPI-SOMEONE ELSE-X@YBL-YESB0000001-612345678909-TEA,0000612345678909,15/07/26,52.00,,"39,948.00"
"""


def _store():
    return {
        "categories": [{"id": "c-rent", "name": "Rent", "user_id": None},
                       {"id": "c-other", "name": "Other", "user_id": None}],
        "transactions": [
            # Already imported from Google Pay (another account) — same UPI ref.
            {"id": "g1", "user_id": "A", "account_id": "acc-gpay", "date": "2026-07-03",
             "amount": 10500, "raw_merchant": "SATHISHREDDYVADICHERLA", "category_id": "c-rent",
             "upi_transaction_id": "612345678901", "fingerprint": "fp-g1"},
            # ANOTHER user's row with a ref that appears in A's file: must not suppress it.
            {"id": "b1", "user_id": "B", "account_id": "acc-b", "date": "2026-07-15",
             "amount": 52, "raw_merchant": "SOMEONE ELSE", "category_id": "c-other",
             "upi_transaction_id": "612345678909", "fingerprint": "fp-b1"},
        ],
        "counterparties": [{"id": "cp-s", "user_id": "A", "name": "SATHISHREDDYVADICHERLA",
                            "kind": "person", "role": "landlord", "role_status": "confirmed",
                            "default_category_id": "c-rent"}],
        "counterparty_aliases": [{"id": "al-1", "user_id": "A", "counterparty_id": "cp-s",
                                  "alias_key": "SATHISHREDDYVADICHERLA",
                                  "raw_example": "SATHISHREDDYVADICHERLA"}],
        "obligations": [], "learning_records": [], "processing_jobs": [],
        "alerts": [], "alert_suppressions": [],
    }


@pytest.fixture
def run(monkeypatch):
    store = _store()
    db = _FakeDB(store)
    monkeypatch.setattr(uploads, "get_supabase_client", lambda: db)
    monkeypatch.setattr(uploads, "archive_statement", lambda *a, **k: None)
    monkeypatch.setattr(uploads, "load_user_overrides", lambda *a, **k: {})
    monkeypatch.setattr(uploads, "resolve_category", lambda *a, **k: (None, None, None))

    async def go():
        await uploads._run_ingestion("job-1", "A", "acc-bank", "csv", "SBI", BANK_CSV)
        return store
    return go


async def test_bank_upload_on_top_of_gpay(run):
    store = await run()
    a_bank = [t for t in store["transactions"] if t.get("account_id") == "acc-bank"]
    amounts = sorted(t["amount"] for t in a_bank)

    # The UPI rent payment was already imported from GPay: skipped, not doubled.
    assert all(t.get("upi_transaction_id") != "612345678901" for t in a_bank)
    # NEFT rent, Pravesh's repayment (money IN) and the Rs 52 tea are new.
    assert amounts == [-10500.0, 52.0, 10500.0]
    # User B's identical reference did not suppress user A's own payment.
    assert any(t.get("upi_transaction_id") == "612345678909" for t in a_bank)


async def test_bank_spelling_joins_the_known_landlord_and_is_filed_as_rent(run):
    store = await run()
    alias_keys = {a["alias_key"]: a["counterparty_id"] for a in store["counterparty_aliases"]}
    assert alias_keys.get("SATHISHREDDY") == "cp-s"
    neft = next(t for t in store["transactions"]
                if t.get("account_id") == "acc-bank" and t["raw_merchant"] == "SATHISH REDDY")
    assert neft["category_id"] == "c-rent"
    # Nothing of user B's was touched.
    assert next(t for t in store["transactions"] if t["id"] == "b1")["category_id"] == "c-other"


async def test_uploading_the_same_bank_file_twice_counts_plain_duplicates(run, monkeypatch):
    store = await run()
    before = len(store["transactions"])
    job_stats = {}
    monkeypatch.setattr(uploads, "_update_job",
                        lambda db, job_id, **f: job_stats.update(f.get("stats") or {}))
    await uploads._run_ingestion("job-2", "A", "acc-bank", "csv", "SBI", BANK_CSV)
    assert len(store["transactions"]) == before
    assert job_stats["duplicates_skipped"] == 3 and job_stats["cross_source_duplicates"] == 1
