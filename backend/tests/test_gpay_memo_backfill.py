"""`fields_from_gpay_memo` must be the exact inverse of the memo `parse_gpay_text` builds."""

from app.services.parser import fields_from_gpay_memo, parse_gpay_text


def test_round_trips_a_parsed_payment():
    text = (
        "07Dec,2025 PaidtoSwiggy ₹158\n"
        "11:39AM UPITransactionID:534166108951\n"
        "PaidbyStateBankofIndia9112\n"
    )
    tx = parse_gpay_text(text)[0]
    got = fields_from_gpay_memo(tx["memo"])
    for key in ("direction", "counterparty", "upi_transaction_id", "funding_source"):
        assert got[key] == tx[key], key


def test_payment_memo():
    got = fields_from_gpay_memo(
        "Paid to | AakashBankar | UPI:605476725532 | PaidbyStateBankofIndia9112"
    )
    assert got == {
        "direction": "debit",
        "counterparty": "AakashBankar",
        "upi_transaction_id": "605476725532",
        "funding_source": "PaidbyStateBankofIndia9112",
    }


def test_received_memo_has_no_funding():
    got = fields_from_gpay_memo("Received from | AnujSharma | UPI:647259296487")
    assert got["direction"] == "credit"
    assert got["counterparty"] == "AnujSharma"
    assert got["upi_transaction_id"] == "647259296487"
    assert got["funding_source"] is None


def test_names_with_spaces_survive():
    got = fields_from_gpay_memo("Paid to | OM TRIPATHI | UPI:1 | PaidbyHDFCBank0741")
    assert got["counterparty"] == "OM TRIPATHI"


def test_other_memos_are_left_alone():
    for memo in (None, "", "NEFT-SALARY-ACME", "UPI/123/Swiggy"):
        assert fields_from_gpay_memo(memo) is None
