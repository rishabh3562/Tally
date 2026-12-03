"""Statements arrive in whatever shape the bank or app chose: a real .xls, an
HTML table saved as ".xls", tab-separated text, a renamed file, a locked PDF,
a scan. Each must either parse, or fail with a reason a person can act on."""

from pathlib import Path

import pytest

from app.services.parser import (StatementError, parse_csv, parse_pdf, parse_statement,
                                 parse_xlsx, sniff_kind)

FIX = Path(__file__).parent / "fixtures"

HEADER = ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.",
          "Deposit Amt.", "Closing Balance"]
ROWS = [
    ["03/06/26", "UPI-SATHISH KUMAR-sathish@okaxis-HDFC0001234-615432198765-RENT",
     "0000615432198765", "03/06/26", "10500.00", "", "45000.00"],
    ["12/06/26", "UPI-PRAVESH RANJAN-pravesh@ybl-SBIN0001-615498765432-UPI",
     "0000615498765432", "12/06/26", "", "6000.00", "51000.00"],
]
PREAMBLE = [["HDFC BANK Ltd.  Statement of account"], ["Account No : XXXX1234"], []]


def _check(txs):
    assert len(txs) == 2
    rent = next(t for t in txs if t["amount"] > 0)
    back = next(t for t in txs if t["amount"] < 0)
    assert rent["amount"] == 10500 and str(rent["date"])[:10] == "2026-06-03"
    assert back["amount"] == -6000                      # money in stays negative


def _html_xls() -> bytes:
    cells = lambda r, tag: "".join(f"<{tag}>{c}</{tag}>" for c in r)
    body = "".join(f"<tr>{cells(r, 'td')}</tr>" for r in PREAMBLE[:2] + ROWS)
    return (f"<html><body><table><tr>{cells(PREAMBLE[0], 'td')}</tr>"
            f"<tr>{cells(HEADER, 'td')}</tr>{body}</table></body></html>").encode()


def _tsv(encoding="utf-8") -> bytes:
    lines = ["\t".join(r) for r in PREAMBLE + [HEADER] + ROWS]
    return "\r\n".join(lines).encode(encoding)


def test_a_real_legacy_xls_parses():
    data = (FIX / "legacy_statement.xls").read_bytes()
    assert sniff_kind(data) == "xls"
    _check(parse_xlsx(data))


def test_an_html_table_named_xls_parses():
    data = _html_xls()
    assert sniff_kind(data) == "html"
    _check(parse_xlsx(data))


@pytest.mark.parametrize("enc", ["utf-8", "utf-16"])
def test_tab_separated_text_named_xls_parses(enc):
    _check(parse_xlsx(_tsv(enc)))


def test_extension_does_not_matter():
    """A .xls renamed .csv, or a CSV renamed .xlsx, still parses."""
    xls = (FIX / "legacy_statement.xls").read_bytes()
    _check(parse_csv(xls))
    _check(parse_xlsx(_tsv()))
    txs, label = parse_statement(xls)
    assert label == "xls"
    _check(txs)
    _check(parse_statement(_html_xls())[0])


def test_locked_pdf_asks_for_a_password_then_opens_with_it():
    data = (FIX / "locked_statement.pdf").read_bytes()
    with pytest.raises(StatementError) as e:
        parse_pdf(data)
    assert e.value.code == "password_required"
    with pytest.raises(StatementError) as e:
        parse_pdf(data, password="wrong")
    assert e.value.code == "wrong_password" and "wrong" not in str(e.value)
    assert parse_pdf(data, password="0101") == []       # opens; just no rows in it


def test_a_scan_says_so_instead_of_format_not_recognised():
    with pytest.raises(StatementError) as e:
        parse_statement((FIX / "blank_scan.pdf").read_bytes())
    assert e.value.code == "no_text_in_pdf"


def test_garbage_is_empty_not_a_crash():
    assert parse_statement(b"hello\nnot a statement\n")[0] == []
    assert parse_statement(b"<html><body>no table here</body></html>")[0] == []
