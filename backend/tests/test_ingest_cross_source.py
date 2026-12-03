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


REVERSAL_CSV = b"""Date,Narration,Withdrawal Amt.,Deposit Amt.
03/07/26,UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-RENT,"10,500.00",
04/07/26,UPI-REV-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-REVERSAL,,"10,500.00"
05/07/26,UPI-CHAI POINT-PAYTMQR281005050101AB@PAYTM-PYTM0123456-NA,"120.00",
06/07/26,UPI-CHAI POINT-PAYTMQR281005050101AB@PAYTM-PYTM0123456-NA,"140.00",
"""


async def test_reversal_and_shared_vpa_digits_are_never_swallowed(run, monkeypatch):
    store = await run()                      # bank file 1 already imported
    job_stats = {}
    monkeypatch.setattr(uploads, "_update_job",
                        lambda db, job_id, **f: job_stats.update(f.get("stats") or {}))
    await uploads._run_ingestion("job-3", "A", "acc-bank-2", "csv", "AUTO", REVERSAL_CSV)
    new = [t for t in store["transactions"] if t.get("account_id") == "acc-bank-2"]
    # The rent debit is the GPay payment (same ref, amount, day): skipped.
    # The reversal shares the ref but is money IN: kept. Both chai payments: kept.
    assert sorted(t["amount"] for t in new) == [-10500.0, 120.0, 140.0]
    assert job_stats["cross_source_duplicates"] == 1 and job_stats["ref_collisions"] == 1


NO_REF_CSV = b"""Date,Narration,Withdrawal Amt.,Deposit Amt.
03/07/26,TRANSFER TO SATHISH,"10,500.00",
"""


async def test_same_amount_same_day_without_a_ref_is_flagged_not_skipped(run, monkeypatch):
    store = await run()
    job_stats = {}
    monkeypatch.setattr(uploads, "_update_job",
                        lambda db, job_id, **f: job_stats.update(f.get("stats") or {}))
    await uploads._run_ingestion("job-4", "A", "acc-bank-3", "csv", "AUTO", NO_REF_CSV)
    assert any(t.get("account_id") == "acc-bank-3" for t in store["transactions"])
    assert job_stats["possible_unmatched_duplicates"] == 1
    assert "worth a look" in job_stats["message"]


async def test_linking_never_overrides_a_row_the_user_filed_by_hand(monkeypatch):
    from app.services.ontology import link_spellings
    store = _store()
    store["categories"].append({"id": "c-dep", "name": "Deposit", "user_id": "A"})
    store["transactions"] += [
        {"id": "n1", "user_id": "A", "date": "2026-07-04", "amount": 10500,
         "raw_merchant": "SATHISH REDDY", "category_id": "c-other"},
        {"id": "n2", "user_id": "A", "date": "2026-06-01", "amount": 21000,
         "raw_merchant": "SATHISH REDDY", "category_id": "c-dep"},     # filed by hand
    ]
    out = link_spellings(_FakeDB(store), "A", [("SATHISHREDDYVADICHERLA", "SATHISH REDDY")])
    cats = {t["id"]: t["category_id"] for t in store["transactions"]}
    assert out["linked"] == 1 and cats["n1"] == "c-rent" and cats["n2"] == "c-dep"
    # The other spelling's own rows are untouched too.
    assert cats["g1"] == "c-rent"


async def test_locked_pdf_fails_with_a_code_and_never_records_the_password(run, monkeypatch):
    from pathlib import Path
    store = await run()
    updates = []
    monkeypatch.setattr(uploads, "_update_job", lambda db, job_id, **f: updates.append(f))
    locked = (Path(__file__).parent / "fixtures" / "locked_statement.pdf").read_bytes()
    before = len(store["transactions"])
    await uploads._run_ingestion("job-9", "A", "acc-bank", "pdf", "AUTO", locked)
    assert updates[-1]["status"] == "failed" and updates[-1]["error"] == "password_required"
    await uploads._run_ingestion("job-10", "A", "acc-bank", "pdf", "AUTO", locked,
                                 password="s3cret-dob")
    assert updates[-1]["error"] == "wrong_password"
    assert "s3cret-dob" not in repr(updates) and len(store["transactions"]) == before


# --------------------------------------------------------------------------
# Order must not matter: Google Pay then bank == bank then Google Pay.

import copy
import datetime as _dt

_GPAY_ROWS = [
    {"source": "upi_app", "date": _dt.date(2026, 7, 3), "amount": 10500.0,
     "raw_merchant": "SATHISHREDDYVADICHERLA", "counterparty": "SATHISHREDDYVADICHERLA",
     "memo": "Paid to | SATHISHREDDYVADICHERLA | UPI:612345678901 | Paid by State Bank of India 9112",
     "direction": "debit", "upi_transaction_id": "612345678901", "txn_time": "11:39",
     "funding_source": "Paid by State Bank of India 9112", "currency": "INR"},
    {"source": "upi_app", "date": _dt.date(2026, 7, 5), "amount": 300.0,
     "raw_merchant": "Zomato", "counterparty": "Zomato",
     "memo": "Paid to | Zomato | UPI:612345678950", "direction": "debit",
     "upi_transaction_id": "612345678950", "txn_time": "20:01", "funding_source": None,
     "currency": "INR"},
]
_BANK_ROWS = [
    # Same rent payment, posted a day later, bank's spelling.
    {"source": "bank", "date": _dt.date(2026, 7, 4), "amount": 10500.0,
     "raw_merchant": "SATHISH REDDY", "counterparty": "SATHISH REDDY",
     "memo": "UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-RENT",
     "direction": "debit", "upi_transaction_id": "612345678901",
     "bank_ref": "0000612345678901", "currency": "INR"},
    {"source": "bank", "date": _dt.date(2026, 7, 4), "amount": 10500.0,
     "raw_merchant": "SATHISH REDDY", "counterparty": "SATHISH REDDY",
     "memo": "NEFT DR-SBIN0001234-SATHISH REDDY-RENT JULY-N1234", "direction": "debit",
     "upi_transaction_id": None, "bank_ref": "N1234", "currency": "INR"},
]


def _empty_store():
    return {"categories": [{"id": "c-other", "name": "Other", "user_id": None}],
            "transactions": [], "counterparties": [], "counterparty_aliases": [],
            "obligations": [], "learning_records": [], "processing_jobs": [],
            "alerts": [], "alert_suppressions": [], "ledger_entries": []}


async def _import(monkeypatch, order):
    store = _empty_store()
    db = _FakeDB(store)
    monkeypatch.setattr(uploads, "get_supabase_client", lambda: db)
    monkeypatch.setattr(uploads, "archive_statement", lambda *a, **k: None)
    monkeypatch.setattr(uploads, "load_user_overrides", lambda *a, **k: {})
    monkeypatch.setattr(uploads, "resolve_category", lambda *a, **k: (None, None, None))
    files = {b"gpay": (_GPAY_ROWS, "acc-gpay"), b"bank": (_BANK_ROWS, "acc-sbi")}
    monkeypatch.setattr(uploads, "parse_statement",
                        lambda data, *a, **k: (copy.deepcopy(files[data][0]), "test"))
    for i, name in enumerate(order):
        await uploads._run_ingestion(f"job-{i}", "A", files[name][1], "pdf", "AUTO", name)
    return store


def _shape(store):
    rows = sorted(
        (t["account_id"], str(t["date"])[:10], float(t["amount"]), t["raw_merchant"],
         t.get("memo"), t.get("txn_time"), t.get("funding_source"), t.get("upi_transaction_id"))
        for t in store["transactions"])
    people = sorted(c["name"] for c in store["counterparties"])
    return rows, people


async def test_upload_order_does_not_change_the_result(monkeypatch):
    a = _shape(await _import(monkeypatch, [b"gpay", b"bank"]))
    b = _shape(await _import(monkeypatch, [b"bank", b"gpay"]))
    assert a == b
    rows, people = a
    assert len(rows) == 3                                # rent once, NEFT, Zomato
    rent = next(r for r in rows if r[7] == "612345678901")
    # The bank's account, the app's name / date / time, both narrations.
    assert rent[0] == "acc-sbi" and rent[3] == "SATHISHREDDYVADICHERLA"
    assert rent[1] == "2026-07-03" and rent[5] == "11:39"
    assert "|| bank: UPI-SATHISH REDDY" in rent[4]
    assert "SATHISHREDDYVADICHERLA" in people and "SATHISH REDDY" not in people


async def test_combining_keeps_the_rows_identity_and_a_hand_filed_category(monkeypatch):
    store = await _import(monkeypatch, [b"bank"])
    rent = next(t for t in store["transactions"] if t.get("upi_transaction_id") == "612345678901")
    rent.update(category_id="c-mine", confidence_score=1.0, note="half is Pravesh's")
    rid = rent["id"]
    await uploads._run_ingestion("job-x", "A", "acc-gpay", "pdf", "AUTO", b"gpay")
    after = next(t for t in store["transactions"] if t["id"] == rid)
    assert after["raw_merchant"] == "SATHISHREDDYVADICHERLA"
    assert after["category_id"] == "c-mine" and after["note"] == "half is Pravesh's"
    assert sum(1 for t in store["transactions"]
               if t.get("upi_transaction_id") == "612345678901") == 1
    # Uploading either file again changes nothing.
    snapshot = copy.deepcopy(store["transactions"])
    await uploads._run_ingestion("job-y", "A", "acc-gpay", "pdf", "AUTO", b"gpay")
    await uploads._run_ingestion("job-z", "A", "acc-sbi", "pdf", "AUTO", b"bank")
    assert store["transactions"] == snapshot


async def test_every_combined_row_can_be_rolled_back(monkeypatch):
    store = await _import(monkeypatch, [b"gpay"])
    before = {t["id"]: dict(t) for t in store["transactions"]}
    stats = {}
    monkeypatch.setattr(uploads, "_update_job",
                        lambda db, job_id, **f: stats.update(f.get("stats") or {}))
    await uploads._run_ingestion("job-b", "A", "acc-sbi", "pdf", "AUTO", b"bank")
    undo = stats["combined_undo"]
    assert len(undo) == 1
    for u in undo:
        row = next(t for t in store["transactions"] if t["id"] == u["id"])
        row.update({k: v for k, v in u.items() if k != "id"})
        assert row == before[u["id"]]


async def test_one_account_for_both_files_still_combines_in_either_order(monkeypatch):
    """GPay and SBI filed under the same account, payee spelled and dated the
    same in both: the fingerprint matches, but it's still two sources to combine."""
    same = copy.deepcopy(_BANK_ROWS[0])
    same.update(date=_dt.date(2026, 7, 3), raw_merchant="SATHISHREDDYVADICHERLA",
                counterparty="SATHISHREDDYVADICHERLA")
    shapes = []
    for order in ([b"gpay", b"bank"], [b"bank", b"gpay"]):
        store = _empty_store()
        db = _FakeDB(store)
        monkeypatch.setattr(uploads, "get_supabase_client", lambda: db)
        monkeypatch.setattr(uploads, "archive_statement", lambda *a, **k: None)
        monkeypatch.setattr(uploads, "load_user_overrides", lambda *a, **k: {})
        monkeypatch.setattr(uploads, "resolve_category", lambda *a, **k: (None, None, None))
        files = {b"gpay": _GPAY_ROWS[:1], b"bank": [same]}
        monkeypatch.setattr(uploads, "parse_statement",
                            lambda data, *a, **k: (copy.deepcopy(files[data]), "test"))
        for i, name in enumerate(order):
            await uploads._run_ingestion(f"j{i}", "A", "acc-sbi", "pdf", "AUTO", name)
        shapes.append(_shape(store))
    assert shapes[0] == shapes[1]
    (row,) = shapes[0][0]
    assert row[5] == "11:39" and "|| bank: " in row[4]


async def test_combining_never_downgrades_a_category_to_other(monkeypatch):
    """Only the bank's spelling matches a rule: both orders end up filed as Rent."""
    results = []
    for order in ([b"gpay", b"bank"], [b"bank", b"gpay"]):
        store = _empty_store()
        store["categories"].append({"id": "c-rent", "name": "Rent", "user_id": None})
        db = _FakeDB(store)
        monkeypatch.setattr(uploads, "get_supabase_client", lambda: db)
        monkeypatch.setattr(uploads, "archive_statement", lambda *a, **k: None)
        monkeypatch.setattr(uploads, "load_user_overrides", lambda *a, **k: {})
        monkeypatch.setattr(uploads, "resolve_category",
                            lambda m, *a, **k: (None, "Rent", 0.8) if m == "SATHISH REDDY"
                            else (None, None, None))
        files = {b"gpay": (_GPAY_ROWS, "acc-gpay"), b"bank": (_BANK_ROWS, "acc-sbi")}
        monkeypatch.setattr(uploads, "parse_statement",
                            lambda data, *a, **k: (copy.deepcopy(files[data][0]), "test"))
        for i, name in enumerate(order):
            await uploads._run_ingestion(f"j{i}", "A", files[name][1], "pdf", "AUTO", name)
        rent = next(t for t in store["transactions"]
                    if t.get("upi_transaction_id") == "612345678901")
        results.append(rent["category_id"])
    assert results == ["c-rent", "c-rent"]
