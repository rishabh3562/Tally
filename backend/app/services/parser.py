"""File parsing service for bank statements."""

import re
from io import BytesIO
from datetime import datetime
import pandas as pd
import pdfplumber
from typing import List, Dict, Any, Optional

from app.services.bank_parser import rows_to_transactions


class StatementError(ValueError):
    """A statement we can name the problem with. ``code`` is machine-readable
    (the UI keys off it); the message is for a person. Never carries a password."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def sniff_kind(file_bytes: bytes) -> str:
    """What a file REALLY is, by its first bytes — not its extension. Indian banks
    routinely hand out a ".xls" that is an HTML table or tab-separated text, and a
    renamed file is common. Returns pdf | xls | xlsx | html | text."""
    head = file_bytes[:1024].lstrip(b"\xef\xbb\xbf").lstrip()
    if file_bytes[:4] == b"%PDF" or head[:4] == b"%PDF":
        return "pdf"
    if file_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "xls"                      # OLE2: real legacy Excel
    if file_bytes[:2] == b"PK":
        return "xlsx"                     # zip container
    low = head[:512].lower()
    if low.startswith(b"<") or b"<table" in low or b"<html" in low:
        return "html"
    return "text"


def _frames_to_transactions(frames) -> List[Dict[str, Any]]:
    """First sheet/table the generic any-bank reader understands."""
    best: List[Dict[str, Any]] = []
    for frame in frames:
        rows = frame.where(frame.notna(), None).values.tolist()
        got = rows_to_transactions(rows)
        if len(got) > len(best):
            best = got
    return best


def parse_tabular(file_bytes: bytes) -> List[Dict[str, Any]]:
    """Any spreadsheet-ish statement (xls, xlsx, HTML-as-xls, CSV/TSV), routed by
    content. Returns [] when nothing transaction-shaped is found."""
    kind = sniff_kind(file_bytes)
    if kind == "xls":
        return _frames_to_transactions(pd.read_excel(
            BytesIO(file_bytes), header=None, dtype=object, sheet_name=None, engine="xlrd").values())
    if kind == "xlsx":
        return _frames_to_transactions(pd.read_excel(
            BytesIO(file_bytes), header=None, dtype=object, sheet_name=None, engine="openpyxl").values())
    if kind == "html":
        from io import StringIO
        text = _decode(file_bytes)
        try:
            tables = pd.read_html(StringIO(text), header=None, flavor="lxml")
        except ValueError:                # "No tables found"
            return []
        return _frames_to_transactions(tables)
    return rows_to_transactions(_csv_rows(file_bytes))


def _decode(file_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = file_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
        if enc == "utf-16" and not file_bytes[:2] in (b"\xff\xfe", b"\xfe\xff"):
            continue                      # only trust utf-16 with a BOM
        return text
    return file_bytes.decode("latin-1", errors="replace")


def parse_statement(file_bytes: bytes, bank_code: str = "HDFC",
                    password: Optional[str] = None) -> tuple[List[Dict[str, Any]], str]:
    """Parse any supported statement, whatever its extension says.
    Returns (transactions, parser_label)."""
    kind = sniff_kind(file_bytes)
    if kind == "pdf":
        return parse_pdf(file_bytes, bank_code, password=password), "pdf"
    if kind in ("xls", "xlsx"):
        return parse_xlsx(file_bytes, bank_code), kind
    if kind == "html":
        return parse_tabular(file_bytes), "html-table"
    return parse_csv(file_bytes, bank_code), "csv"


# Bank-specific column mappings
BANK_PARSERS = {
    "HDFC": {
        "date_column": "Txn Date",
        "amount_column": "Debit Amount",
        "merchant_column": "Description",
        "memo_column": "Description",
        "skip_rows": 0,
    },
    "ICICI": {
        "date_column": "Transaction Date",
        "amount_column": "Amount",
        "merchant_column": "Narration",
        "memo_column": "Narration",
        "skip_rows": 0,
    },
    "SBI": {
        "date_column": "Date",
        "amount_column": "Debit",
        "merchant_column": "Description",
        "memo_column": "Description",
        "skip_rows": 0,
    },
    "AXIS": {
        "date_column": "Transaction Date",
        "amount_column": "Debit Amount",
        "merchant_column": "Transaction Details",
        "memo_column": "Transaction Details",
        "skip_rows": 0,
    },
    "KOTAK": {
        "date_column": "Date",
        "amount_column": "Withdrawal Amt.",
        "merchant_column": "Narration",
        "memo_column": "Narration",
        "skip_rows": 0,
    },
}


# --- Google Pay (UPI) statement parsing --------------------------------------
# GPay statements are text (not tables): each transaction spans a few lines,
#   07Dec,2025 PaidtoSwiggy ₹158
#   11:39AM UPITransactionID:534166108951
#   PaidbyStateBankofIndia9112
# pdfplumber strips most spaces, so the regexes tolerate the "no space" form.
_GPAY_HEADER = re.compile(
    r'^(\d{1,2}[A-Za-z]{3},\d{4})\s+(Paid ?to|Received ?from)\s*(.+?)\s*₹\s*([\d,]+(?:\.\d+)?)$'
)
_GPAY_TXN_ID = re.compile(r'UPI\s*Transaction\s*ID[:\s]*(\d+)', re.IGNORECASE)
_GPAY_FUNDING = re.compile(r'Paid ?(?:by|to)\s*(.+)', re.IGNORECASE)
_GPAY_TIME = re.compile(r'(\d{1,2}):(\d{2})\s*([AP]M)', re.IGNORECASE)


def looks_like_gpay(text: str) -> bool:
    """Heuristic: does this PDF text look like a Google Pay statement?"""
    compact = text.replace(" ", "").lower()
    return (
        "googlepay" in compact
        or "upitransactionid" in compact
        or ("transactionstatement" in compact and "upi" in compact)
    )


def parse_gpay_text(text: str) -> List[Dict[str, Any]]:
    """Parse Google Pay statement text into transactions.

    Money out ("Paid to") is stored as a positive amount (an expense); money in
    ("Received from") is stored negative, matching the app's spending-sum
    convention. Direction, UPI transaction id, time-of-day and funding source are
    now returned as first-class fields (and still summarised in the memo for
    human display).
    """
    lines = text.split("\n")
    transactions: List[Dict[str, Any]] = []

    for i, raw_line in enumerate(lines):
        m = _GPAY_HEADER.match(raw_line.strip())
        if not m:
            continue

        date_str, direction, merchant, amount_str = m.groups()
        try:
            date_obj = datetime.strptime(date_str, "%d%b,%Y").date()
        except ValueError:
            continue

        try:
            amount = float(amount_str.replace(",", ""))
        except ValueError:
            continue

        is_credit = direction.replace(" ", "").lower() == "receivedfrom"

        # Look ahead a couple of lines for the UPI id, time and funding source.
        txn_id = None
        funding = None
        txn_time = None
        for j in (i + 1, i + 2):
            if j < len(lines):
                if not txn_id:
                    tid = _GPAY_TXN_ID.search(lines[j])
                    if tid:
                        txn_id = tid.group(1)
                if not txn_time:
                    tm = _GPAY_TIME.search(lines[j])
                    if tm:
                        txn_time = _to_24h(tm.group(1), tm.group(2), tm.group(3))
                if "Paidby" in lines[j].replace(" ", ""):
                    funding = lines[j].strip()

        merchant = merchant.strip()
        direction_label = "credit" if is_credit else "debit"
        memo_parts = ["Received from" if is_credit else "Paid to", merchant]
        if txn_id:
            memo_parts.append(f"UPI:{txn_id}")
        if funding:
            memo_parts.append(funding)

        transactions.append({
            "date": date_obj,
            "amount": -amount if is_credit else amount,
            "raw_merchant": merchant,
            "counterparty": merchant,
            "memo": " | ".join(memo_parts),
            "currency": "INR",
            "direction": direction_label,
            "upi_transaction_id": txn_id,
            "txn_time": txn_time,
            "funding_source": funding,
            "source": "upi_app",
        })

    return transactions


_GPAY_MEMO = re.compile(r'^(Paid to|Received from) \| (.+?)(?: \| UPI:(\d+))?(?: \| (Paid ?by.+))?$')


def fields_from_gpay_memo(memo: Optional[str]) -> Optional[Dict[str, Any]]:
    """Recover the first-class GPay fields from the memo ``parse_gpay_text`` built.

    The inverse of the ``" | ".join(memo_parts)`` above. Exists because rows
    imported before migration 001 lost ``direction`` / ``counterparty`` /
    ``upi_transaction_id`` / ``funding_source`` (the insert stripped them and
    retried) while the memo kept all four. ``txn_time`` is not in the memo, so it
    cannot be recovered. Returns None for a memo of any other shape.
    """
    if not memo:
        return None
    m = _GPAY_MEMO.match(memo.strip())
    if not m:
        return None
    verb, counterparty, txn_id, funding = m.groups()
    return {
        "direction": "credit" if verb == "Received from" else "debit",
        "counterparty": counterparty.strip(),
        "upi_transaction_id": txn_id,
        "funding_source": funding.strip() if funding else None,
    }


def _to_24h(hour: str, minute: str, meridiem: str) -> str:
    """Convert '11', '39', 'PM' -> '23:39:00' (a Postgres TIME literal)."""
    h = int(hour) % 12
    if meridiem.upper() == "PM":
        h += 12
    return f"{h:02d}:{int(minute):02d}:00"


def parse_pdf(file_bytes: bytes, bank_code: str = "HDFC",
              password: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Parse transactions from a PDF statement.

    Auto-detects Google Pay/UPI statements (which are line-based text, not
    tables) and routes them to the GPay parser; otherwise falls back to the
    table-based bank parser selected by ``bank_code``.

    Returns:
        List of transaction dictionaries with keys:
        {date, amount, raw_merchant, memo, currency}
    """
    transactions = []

    try:
        pdf_cm = _open_pdf(file_bytes, password)
    except StatementError:
        raise
    try:
        with pdf_cm as pdf:
            full_text = "\n".join((page.extract_text() or "") for page in pdf.pages)
            if not full_text.strip():
                raise StatementError(
                    "no_text_in_pdf",
                    "This PDF has no readable text — it is probably a scan or photo. "
                    "Download the statement again from the bank/app (not a scan), "
                    "or export it as Excel/CSV.")

            if looks_like_gpay(full_text):
                return parse_gpay_text(full_text)

            # Any bank: gather every table row on every page (the header is
            # usually only on page 1) and let the generic reader find it.
            all_rows = [row for page in pdf.pages for table in (page.extract_tables() or [])
                        for row in table if row]
            generic = rows_to_transactions(all_rows)
            if generic:
                return generic

            for page in pdf.pages:
                # Legacy per-bank mapping (header must be each table's first row).
                tables = page.extract_tables()
                if not tables:
                    continue

                for table in tables:
                    if not table or len(table) < 2:
                        continue

                    # Use first row as header
                    headers = table[0]
                    for row in table[1:]:
                        try:
                            tx = _parse_row(row, headers, bank_code)
                            if tx:
                                transactions.append(tx)
                        except Exception:
                            continue

    except StatementError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to parse PDF: {str(e)}")

    return transactions


def _is_password_error(e: BaseException) -> bool:
    seen = 0
    while e is not None and seen < 5:
        name = type(e).__name__
        if "Password" in name or "Encryption" in name:
            return True
        if name == "PdfminerException" and e.args and isinstance(e.args[0], BaseException):
            e = e.args[0]
        else:
            e = e.__cause__ or e.__context__
        seen += 1
    return False


def _open_pdf(file_bytes: bytes, password: Optional[str]):
    """Open (and force-decrypt) a PDF, mapping lock problems to StatementError.
    The password is used here only and never logged or stored."""
    try:
        pdf = pdfplumber.open(BytesIO(file_bytes), password=password or "")
        _ = pdf.pages            # decryption happens lazily; make it happen now
        if pdf.pages:
            pdf.pages[0].extract_text()
        return pdf
    except Exception as e:
        if _is_password_error(e):
            if password:
                raise StatementError(
                    "wrong_password",
                    "That password didn't open the PDF. Bank statements usually use "
                    "something like your date of birth or customer ID — check the "
                    "bank's email for the exact format.") from None
            raise StatementError(
                "password_required",
                "This PDF is password-protected. Enter its password and upload again.") from None
        raise ValueError(f"Failed to open PDF: {e}") from None


def _csv_rows(file_bytes: bytes) -> List[List[Any]]:
    """Raw CSV rows, tolerant of preambles with a different column count (which
    pandas rejects) and of the encodings banks actually use."""
    import csv
    import io
    text = _decode(file_bytes)
    # The sniffer is easily fooled by a one-column bank preamble, so pick the
    # delimiter that yields the most rows with several cells.
    best: List[List[Any]] = []
    best_score = -1
    for delim in (",", "	", ";", "|"):
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        score = sum(1 for r in rows if len(r) >= 3)
        if score > best_score:
            best, best_score = rows, score
    return best


def parse_csv(file_bytes: bytes, bank_code: str = "HDFC") -> List[Dict[str, Any]]:
    """
    Parse transactions from a CSV statement.

    Args:
        file_bytes: CSV file contents
        bank_code: Bank identifier

    Returns:
        List of transaction dictionaries
    """
    generic = parse_tabular(file_bytes)
    if generic:
        return generic
    if sniff_kind(file_bytes) != "text":
        return []
    try:
        df = pd.read_csv(BytesIO(file_bytes))
        transactions = []

        for _, row in df.iterrows():
            try:
                tx = _parse_row(row.to_list(), row.index.to_list(), bank_code)
                if tx:
                    transactions.append(tx)
            except Exception:
                continue

        return transactions
    except Exception as e:
        raise ValueError(f"Failed to parse CSV: {str(e)}")


def parse_xlsx(file_bytes: bytes, bank_code: str = "HDFC") -> List[Dict[str, Any]]:
    """
    Parse transactions from an Excel statement.

    Args:
        file_bytes: Excel file contents
        bank_code: Bank identifier

    Returns:
        List of transaction dictionaries
    """
    try:
        generic = parse_tabular(file_bytes)
        if generic:
            return generic
    except Exception:
        pass
    if sniff_kind(file_bytes) not in ("xls", "xlsx"):
        return []
    try:
        df = pd.read_excel(BytesIO(file_bytes))
        transactions = []

        for _, row in df.iterrows():
            try:
                tx = _parse_row(row.to_list(), row.index.to_list(), bank_code)
                if tx:
                    transactions.append(tx)
            except Exception:
                continue

        return transactions
    except Exception as e:
        raise ValueError(f"Failed to parse Excel: {str(e)}")


def _parse_row(
    row: List[Any], headers: List[str], bank_code: str
) -> Dict[str, Any] | None:
    """
    Parse a single transaction row.

    Args:
        row: List of values from the row
        headers: List of header column names
        bank_code: Bank identifier

    Returns:
        Transaction dict or None if parsing fails
    """
    parser_config = BANK_PARSERS.get(bank_code.upper())
    if not parser_config:
        return None

    try:
        # Create a simple dict from headers and row values
        row_dict = dict(zip(headers, row))

        date_str = row_dict.get(parser_config["date_column"], "").strip()
        amount_str = row_dict.get(parser_config["amount_column"], "").strip()
        merchant_str = row_dict.get(parser_config["merchant_column"], "").strip()
        memo_str = row_dict.get(parser_config["memo_column"], "").strip()

        if not all([date_str, amount_str, merchant_str]):
            return None

        # Parse date (try multiple formats)
        date_obj = None
        for fmt in ["%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y", "%m/%d/%Y", "%Y-%m-%d"]:
            try:
                date_obj = datetime.strptime(date_str, fmt).date()
                break
            except ValueError:
                continue

        if not date_obj:
            return None

        # Parse amount (handle INR currency)
        amount = float(amount_str.replace(",", "").replace("₹", "").strip())

        return {
            "date": date_obj,
            "amount": amount,
            "raw_merchant": merchant_str,
            "memo": memo_str or merchant_str,
            "currency": "INR",
        }

    except Exception:
        return None
