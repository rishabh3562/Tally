"""Bank-statement reading that isn't tied to one bank's column names.

Every Indian bank exports the same few things under different labels, often
below a preamble of account details:

    date        Txn Date / Transaction Date / Date / Tran Date / Value Date
    narration   Narration / Description / Particulars / Transaction Details / Remarks
    debit       Withdrawal Amt. / Debit / Debit Amount / Withdrawals / Dr
    credit      Deposit Amt. / Credit / Credit Amount / Deposits / Cr
    amount      Amount (+ a Dr/Cr column, or a "Cr"/"Dr" suffix on the value)

So we find the header row ourselves (the first row that names a date, a
narration and at least one money column), map columns by MEANING, keep both
money out (positive) and money in (negative), and pull the payee and the UPI
reference out of the narration. The UPI reference is the same id Google Pay
shows, which is what lets a bank row and a GPay row be recognised as one payment.

Pure functions only; the ingestion pipeline decides what to store.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Iterable, Optional

# ----------------------------------------------------------------- columns

_ROLE_HEADERS: dict[str, tuple[str, ...]] = {
    # Checked in order: the first role a header matches wins, and within a role
    # an exact match beats a substring match.
    "date": ("txn date", "transaction date", "tran date", "trans date", "posting date",
             "date", "value date", "value dt"),
    "narration": ("narration", "description", "particulars", "transaction details",
                  "transaction remarks", "remarks", "details", "transaction description"),
    "debit": ("withdrawal amt", "withdrawal amount", "withdrawals", "withdrawal",
              "debit amount", "debit amt", "debit", "dr amount", "dr"),
    "credit": ("deposit amt", "deposit amount", "deposits", "deposit", "credit amount",
               "credit amt", "credit", "cr amount", "cr"),
    "drcr": ("dr cr", "cr dr", "debit credit", "type", "txn type",
             "transaction type"),
    "amount": ("amount", "transaction amount", "txn amount", "amount inr", "amount (inr)"),
    "ref": ("chq ref no", "ref no", "reference no", "cheque no", "chq no",
            "ref no cheque no", "utr", "utr no", "reference"),
}
_SKIP_HEADERS = ("balance", "closing", "opening", "sr no", "s no", "sl no", "serial")


def _norm_header(h: Any) -> str:
    s = str(h or "").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def map_columns(headers: list[Any]) -> dict[str, int]:
    """Header row -> {role: column index}. Missing roles are simply absent."""
    cols: dict[str, int] = {}
    norm = [_norm_header(h) for h in headers]
    for exact in (True, False):
        for i, h in enumerate(norm):
            if not h or i in cols.values() or any(h.startswith(s) for s in _SKIP_HEADERS):
                continue
            for role, names in _ROLE_HEADERS.items():
                if role in cols:
                    continue
                hit = (h in names) if exact else any(
                    re.search(rf"\b{re.escape(n)}\b", h) for n in names if len(n) > 2)
                if hit:
                    # "Value Date" only stands in when there's no transaction date.
                    cols[role] = i
                    break
    if "date" in cols and norm[cols["date"]].startswith("value"):
        for i, h in enumerate(norm):
            if h in ("txn date", "transaction date", "tran date", "date", "posting date"):
                cols["date"] = i
    return cols


def _is_header(cols: dict[str, int]) -> bool:
    return "date" in cols and "narration" in cols and (
        "debit" in cols or "credit" in cols or "amount" in cols)


def find_header(rows: list[list[Any]], scan: int = 60) -> Optional[tuple[int, dict[str, int]]]:
    """Index of the header row and its column map, skipping any preamble."""
    for i, row in enumerate(rows[:scan]):
        cols = map_columns(list(row))
        if _is_header(cols):
            return i, cols
    return None


# ----------------------------------------------------------------- values

_DATE_FORMATS = (
    "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y", "%d.%m.%y",
    "%d %b %Y", "%d %b %y", "%d-%b-%Y", "%d-%b-%y", "%d %B %Y", "%d-%B-%Y",
    "%Y-%m-%d", "%Y/%m/%d", "%b %d, %Y", "%d/%b/%Y",
)


def parse_date(value: Any) -> Optional[datetime.date]:
    """Day-first, as Indian statements are. Excel datetimes pass straight through."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if hasattr(value, "to_pydatetime"):          # pandas Timestamp
        try:
            return value.to_pydatetime().date()
        except Exception:
            return None
    s = str(value).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    s = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?(\s*[AP]M)?$", "", s, flags=re.I)  # drop a time
    for fmt in _DATE_FORMATS:
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_money(value: Any) -> tuple[Optional[float], Optional[str]]:
    """'1,23,456.00 Cr' -> (123456.0, 'cr'). Blank / '-' / 0 -> (None, None)."""
    if value is None:
        return None, None
    if isinstance(value, (int, float)):
        if value != value or value == 0:     # NaN or zero
            return None, None
        return abs(float(value)), ("dr" if value < 0 else None)
    s = str(value).strip()
    if not s or s.lower() in ("nan", "-", "--", "none"):
        return None, None
    side = None
    m = re.search(r"\b(cr|dr)\.?\s*$", s, re.I)
    if m:
        side = m.group(1).lower()
        s = s[:m.start()]
    neg = s.strip().startswith("-") or (s.strip().startswith("(") and s.strip().endswith(")"))
    s = re.sub(r"[^\d.]", "", s)
    if not s or s == ".":
        return None, None
    try:
        amt = float(s)
    except ValueError:
        return None, None
    if amt == 0:
        return None, None
    if neg and side is None:
        side = "dr"
    return amt, side


# ----------------------------------------------------------------- narration

_UPI_REF = re.compile(r"\d{12}")
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_STOP = {
    "UPI", "DR", "CR", "P2A", "P2M", "P2P", "TO", "BY", "FROM", "TRANSFER", "TRF", "PAYMENT",
    "PAY", "SENT", "RECEIVED", "COLLECT", "REQUEST", "NEFT", "IMPS", "RTGS", "MOB", "MB",
    "INB", "NA", "NULL", "OK", "REV", "REVERSAL", "UPIINTENT", "UPI INTENT", "IN",
    "YES", "SBI", "HDFC", "ICICI", "AXIS", "KOTAK", "BOB", "PNB", "IDFC", "PAYTM", "BHIM",
    "GPAY", "PHONEPE", "BANK", "LTD", "PHONE", "USING", "STATE", "OF", "INDIA", "THE",
    "NOTE", "REMARK", "REMARKS", "PAID", "VIA", "AND",
}
_BANK_CODE = re.compile(r"^(SBIN|HDFC|ICIC|UTIB|KKBK|YESB|PUNB|BARB|IDFB|PYTM|AIRP|FDRL|"
                        r"INDB|CNRB|UBIN|IOBA|BKID|CBIN|IBKL|RATN|AUBL|JIOP|KARB|SCBL)\w*$")


def _name_like(tok: str) -> bool:
    t = tok.strip(" .").upper()
    if len(t) < 3 or "@" in t or _IFSC.match(t) or _BANK_CODE.match(t):
        return False
    if all(w in _STOP for w in t.split()):
        return False          # "TO TRANSFER", "NEFT CR", "Payment from Phone"
    letters = sum(c.isalpha() for c in t)
    return letters >= 3 and letters >= 0.7 * len(t.replace(" ", ""))


def parse_narration(narration: str) -> dict[str, Any]:
    """Payee, UPI reference, VPA and the payment rail from a bank narration.

    Handles the common shapes, e.g.
      SBI   'TO TRANSFER-UPI/DR/412345678901/SATHISH R/SBIN/sathish@okaxis/Rent'
      HDFC  'UPI-SATHISH REDDY-SATHISH@OKAXIS-SBIN0001234-412345678901-RENT'
      Axis  'UPI/P2A/412345678901/SATHISH REDDY/State Bank/rent'
      IMPS  'IMPS/P2A/412345678901/PRAVESH/...' ; NEFT 'NEFT-N123...-PRAVESH TRIVEDI-...'
    Anything else (ATM, card, charges) keeps the cleaned narration as the payee.
    """
    text = re.sub(r"\s+", " ", str(narration or "")).strip()
    up = text.upper()
    rail = next((r for r in ("UPI", "IMPS", "NEFT", "RTGS") if re.search(rf"\b{r}\b", up)), None)
    vpa = next((t for t in re.split(r"[/\s-]+", text) if re.match(r"^[\w.\-]+@[\w.]+$", t)), None)
    # The reference is a WHOLE 12-digit token. Never digits inside a VPA
    # ("919876543210@ybl", "paytmqr281005050101ab@paytm"): those repeat on every
    # payment to that person/shop and would make distinct payments look identical.
    ref = None
    if rail in ("UPI", "IMPS"):
        for tok in re.split(r"[/\s|:\-]+", text):
            if "@" not in tok and _UPI_REF.fullmatch(tok):
                ref = tok
                break

    payee = None
    if rail:
        toks = re.split(r"[/|]|(?<=\S)-(?=\S)|\s-\s", text)
        # Banks that print the payee name put it BEFORE the VPA; anything after
        # the VPA is a bank name or the payer's note (ICICI has no name at all).
        cut = next((i for i, t in enumerate(toks) if "@" in t), len(toks))
        for tok in toks[:cut]:
            if _name_like(tok) and not re.search(r"\d{4,}", tok):
                payee = tok.strip(" .")
                break
        if not payee and vpa:
            payee = vpa.split("@")[0]
    if not payee:
        payee = re.sub(r"\b\d{6,}\b", "", text).strip(" -/") or text
    return {"payee": payee, "upi_ref": ref if rail == "UPI" else None,
            "ref": ref, "vpa": vpa, "rail": rail}


# ----------------------------------------------------------------- rows


def rows_to_transactions(rows: Iterable[list[Any]]) -> list[dict[str, Any]]:
    """Table rows (any bank, any preamble) -> transactions in the pipeline's shape.

    Amount sign follows the app: positive = money out, negative = money in.
    Returns [] when no header row is recognised (the caller then tries the
    legacy per-bank mapping)."""
    rows = [list(r) for r in rows]
    found = find_header(rows)
    if not found:
        return []
    start, cols = found
    out: list[dict[str, Any]] = []

    def cell(row: list[Any], role: str) -> Any:
        i = cols.get(role)
        return row[i] if i is not None and i < len(row) else None

    for row in rows[start + 1:]:
        if not any(str(c or "").strip() for c in row):
            continue
        d = parse_date(cell(row, "date"))
        narration = re.sub(r"\s+", " ", str(cell(row, "narration") or "")).strip()
        if d is None or not narration or narration.lower() == "nan":
            continue                       # totals, footers, wrapped lines

        debit, _ = parse_money(cell(row, "debit"))
        credit, _ = parse_money(cell(row, "credit"))
        if debit:
            amount = debit
        elif credit:
            amount = -credit
        else:
            amt, side = parse_money(cell(row, "amount"))
            if not amt:
                continue
            kind = _norm_header(cell(row, "drcr"))
            if kind.startswith("c") or side == "cr":
                amount = -amt
            else:
                amount = amt

        info = parse_narration(narration)
        out.append({
            "source": "bank",
            "date": d,
            "amount": amount,
            "raw_merchant": info["payee"],
            "counterparty": info["payee"],
            "memo": narration,
            "currency": "INR",
            "direction": "debit" if amount > 0 else "credit",
            "upi_transaction_id": info["upi_ref"],
            # A bank's own reference (cheque/ref column, else the IMPS ref) keeps
            # two genuine same-day, same-amount payments apart in the fingerprint.
            "bank_ref": str(cell(row, "ref") or "").strip() or info["ref"],
        })
    return out
