"""Bank statements from any bank: headers found by meaning, money in AND out kept,
payee and UPI reference pulled out of the narration."""

import datetime

import pytest

from app.services.bank_parser import (
    find_header, map_columns, parse_date, parse_money, parse_narration, rows_to_transactions,
)

D = datetime.date


# ---------------------------------------------------------------- headers


def test_hdfc_style_columns():
    cols = map_columns(["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.",
                        "Deposit Amt.", "Closing Balance"])
    assert cols == {"date": 0, "narration": 1, "ref": 2, "debit": 4, "credit": 5}


def test_sbi_style_columns_prefer_txn_date_over_value_date():
    cols = map_columns(["Txn Date", "Value Date", "Description", "Ref No./Cheque No.",
                        "Debit", "Credit", "Balance"])
    assert cols["date"] == 0 and cols["narration"] == 2 and cols["debit"] == 4
    assert cols["credit"] == 5 and "balance" not in cols


def test_value_date_alone_is_used_when_nothing_better():
    cols = map_columns(["Value Date", "Particulars", "Amount", "Dr/Cr"])
    assert cols == {"date": 0, "narration": 1, "amount": 2, "drcr": 3}


def test_header_is_found_below_a_preamble():
    rows = [
        ["Account Name : MR X", "", ""],
        ["Account Number : 0000", "", ""],
        [],
        ["Statement from 01/06/2026 to 30/06/2026", "", ""],
        ["Tran Date", "Particulars", "Withdrawals", "Deposits", "Balance"],
        ["01-06-2026", "UPI/DR/612345678901/SATHISH R/SBIN/sat@okaxis/Rent", "10,500.00", "", "5,000"],
    ]
    idx, cols = find_header(rows)
    assert idx == 4 and cols["debit"] == 2 and cols["credit"] == 3


# ---------------------------------------------------------------- values


@pytest.mark.parametrize("raw,expected", [
    ("03/06/2026", D(2026, 6, 3)), ("03-06-26", D(2026, 6, 3)), ("03 Jun 2026", D(2026, 6, 3)),
    ("03-Jun-2026", D(2026, 6, 3)), ("2026-06-03", D(2026, 6, 3)),
    ("03/06/2026 10:15 AM", D(2026, 6, 3)), (datetime.datetime(2026, 6, 3, 9), D(2026, 6, 3)),
    ("", None), ("Opening Balance", None),
])
def test_dates_are_day_first(raw, expected):
    assert parse_date(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("1,23,456.50", (123456.5, None)), ("10,500.00 Cr", (10500.0, "cr")),
    ("₹ 52.00 Dr", (52.0, "dr")), ("-250", (250.0, "dr")), (250.0, (250.0, None)),
    ("", (None, None)), ("-", (None, None)), (float("nan"), (None, None)), ("0.00", (None, None)),
])
def test_money(raw, expected):
    assert parse_money(raw) == expected


# ---------------------------------------------------------------- narration


@pytest.mark.parametrize("narration,payee,ref", [
    ("TO TRANSFER-UPI/DR/612345678901/SATHISH R/SBIN/sathish@okaxis/Rent", "SATHISH R", "612345678901"),
    ("UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-RENT", "SATHISH REDDY", "612345678901"),
    ("UPI/P2A/612345678901/PRAVESH RANJAN/State Bank/rent", "PRAVESH RANJAN", "612345678901"),
    ("BY TRANSFER-UPI/CR/612345678902/PRAVESH RANJAN T/YESB/pravesh@ybl/june rent", "PRAVESH RANJAN T", "612345678902"),
    ("UPI/612345678903/Payment from Phone/swiggy@icici/ICICI Bank/ICIxxx", "swiggy", "612345678903"),
])
def test_upi_narrations(narration, payee, ref):
    info = parse_narration(narration)
    assert info["payee"] == payee and info["upi_ref"] == ref and info["rail"] == "UPI"


def test_neft_payee_is_not_the_ifsc_or_rail():
    info = parse_narration("NEFT CR-YESB0000001-PRAVESH TRIVEDI-0000000-N123456789")
    assert info["payee"] == "PRAVESH TRIVEDI" and info["upi_ref"] is None


def test_card_and_atm_keep_the_narration_without_long_numbers():
    info = parse_narration("ATW-416021XXXXXX1234-S1ANDL01-HYDERABAD")
    assert info["rail"] is None and info["upi_ref"] is None and info["payee"]


# ---------------------------------------------------------------- rows


def test_split_debit_credit_columns_keep_money_in():
    rows = [
        ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
        ["03/06/26", "UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-612345678901-RENT",
         "0000612345678901", "03/06/26", "10,500.00", "", "40,000.00"],
        ["12/06/26", "UPI-PRAVESH RANJAN-PRAVESH@YBL-YESB0000001-612345678902-RENT SHARE",
         "0000612345678902", "12/06/26", "", "10,500.00", "50,500.00"],
        ["", "STATEMENT SUMMARY", "", "", "", "", ""],
    ]
    out = rows_to_transactions(rows)
    assert [(t["date"], t["amount"], t["raw_merchant"]) for t in out] == [
        (D(2026, 6, 3), 10500.0, "SATHISH REDDY"),
        (D(2026, 6, 12), -10500.0, "PRAVESH RANJAN"),
    ]
    assert out[0]["upi_transaction_id"] == "612345678901" and out[1]["direction"] == "credit"


def test_single_amount_column_with_dr_cr_marker():
    rows = [
        ["Transaction Date", "Transaction Details", "Amount", "Type"],
        ["05-Jun-2026", "UPI/P2A/612345678905/APARAJIT KUMAR/HDFC/food", "450.00", "DR"],
        ["06-Jun-2026", "UPI/P2A/612345678906/PRAVESH RANJAN/YESB/split", "300.00", "CR"],
    ]
    out = rows_to_transactions(rows)
    assert [t["amount"] for t in out] == [450.0, -300.0]


def test_cr_suffix_on_the_amount():
    rows = [["Date", "Description", "Amount"],
            ["07/06/2026", "NEFT CR-YESB0000001-PRAVESH TRIVEDI-X-N1", "2,000.00 Cr"],
            ["08/06/2026", "ATW-416021XXXXXX1234-S1ANDL01-HYDERABAD", "1,000.00 Dr"]]
    assert [t["amount"] for t in rows_to_transactions(rows)] == [-2000.0, 1000.0]


def test_unrecognised_table_returns_nothing():
    assert rows_to_transactions([["foo", "bar"], ["1", "2"]]) == []


def test_digits_inside_a_vpa_are_never_the_reference():
    # 91 + phone number is a 12-digit run inside the VPA; the real ref comes later.
    info = parse_narration("UPI-RAMU TEA-919876543210@YBL-YESB0000001-612345678907-TEA")
    assert info["upi_ref"] == "612345678907" and info["payee"] == "RAMU TEA"


def test_paytm_qr_vpa_digits_are_not_a_reference():
    info = parse_narration("UPI-CHAI POINT-PAYTMQR281005050101AB@PAYTM-PYTM0123456-NA")
    assert info["upi_ref"] is None
