"""Open password-protected statements from details the user saved once.

Indian banks lock e-statements with a password built from personal details —
first letters of the name + date of birth, the last digits of the mobile + DOB,
the customer ID, the PAN... The exact recipe differs per bank and changes over
time, so nothing here claims "bank X uses Y". The user saves the details
(``Profile``); we expand a broad list of COMMON FORMATS plus the user's own
formats and remembered passwords into candidates, and try them (fast: hundreds
per second). The format that worked is remembered by NAME so it is tried first
next time. Passwords and details never go to logs, job stats or the browser.

Details are stored as one Fernet-encrypted blob (key: ``PDF_SECRETS_KEY``).
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from itertools import product
from typing import Any, Iterable, Optional

MAX_CANDIDATES = 1000

# Placeholders a format may use. The UI lists these.
PLACEHOLDERS = {
    "NAME4": "first 4 letters of your first name, CAPITALS (RISH)",
    "name4": "first 4 letters, lowercase (rish)",
    "Name4": "first 4 letters, Capitalised (Rish)",
    "FIRSTNAME": "first name, CAPITALS", "firstname": "first name, lowercase",
    "DDMM": "birth day+month (0101)", "DDMMYY": "(010199)", "DDMMYYYY": "(01011999)",
    "YYYY": "birth year", "YYYYMMDD": "(19990101)",
    "MOB": "mobile (10 digits)", "MOB4": "last 4 of mobile", "MOB5": "last 5 of mobile",
    "MOB6": "last 6 of mobile",
    "PAN": "PAN, CAPITALS", "pan": "PAN, lowercase",
    "CUSTID": "a customer ID / CRN", "ACC": "an account number",
    "ACC4": "last 4 of an account number", "CARD4": "last 4 of a card",
}

# Common formats, broad on purpose (a wrong guess costs ~1 ms). Not tied to banks.
COMMON_FORMATS = [
    "{CUSTID}", "{PAN}", "{pan}", "{DDMMYYYY}", "{DDMMYY}", "{DDMM}", "{YYYYMMDD}", "{MOB}",
    "{NAME4}{DDMM}", "{name4}{DDMM}", "{Name4}{DDMM}",
    "{NAME4}{DDMMYY}", "{name4}{DDMMYY}", "{Name4}{DDMMYY}",
    "{NAME4}{DDMMYYYY}", "{name4}{DDMMYYYY}", "{Name4}{DDMMYYYY}",
    "{NAME4}{YYYY}", "{name4}{YYYY}", "{NAME4}{MOB4}", "{name4}{MOB4}",
    "{FIRSTNAME}{DDMM}", "{firstname}{DDMM}", "{FIRSTNAME}{YYYY}", "{firstname}{YYYY}",
    "{MOB5}{DDMMYY}", "{MOB4}{DDMMYY}", "{MOB4}{DDMM}", "{MOB6}{DDMMYY}",
    "{DDMMYY}{MOB4}", "{DDMMYYYY}{MOB4}", "{DDMM}{MOB4}",
    "{CUSTID}{DDMM}", "{CUSTID}{DDMMYY}",
    "{ACC}", "{ACC4}{DDMMYY}", "{ACC4}{DDMM}", "{DDMMYY}{ACC4}",
    "{CARD4}{DDMM}", "{CARD4}{DDMMYY}", "{CARD4}{DDMMYYYY}",
    "{DDMMYYYY}{CARD4}", "{DDMM}{CARD4}", "{NAME4}{CARD4}", "{name4}{CARD4}",
    "{PAN}{DDMMYYYY}", "{pan}{DDMMYYYY}",
]

_PH = re.compile(r"\{([A-Za-z0-9]+)\}")


@dataclass
class Profile:
    full_name: str = ""
    dob: str = ""                       # ISO yyyy-mm-dd
    mobile: str = ""
    pan: str = ""
    customer_ids: list[str] = field(default_factory=list)
    account_numbers: list[str] = field(default_factory=list)
    card_last4: list[str] = field(default_factory=list)
    formats: list[str] = field(default_factory=list)       # the user's own, e.g. "{NAME4}{DDMM}"
    passwords: list[str] = field(default_factory=list)     # remembered literal passwords

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Profile":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d and d[k] is not None}
        return cls(**known)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def clean(p: Profile) -> Profile:
    """Normalise what the user typed (digits only where digits are meant)."""
    digits = lambda s: re.sub(r"\D", "", s or "")
    uniq = lambda xs: list(dict.fromkeys(x for x in xs if x))
    dob = (p.dob or "").strip()
    if dob:
        date.fromisoformat(dob)          # ValueError for a bad date
    return Profile(
        full_name=" ".join((p.full_name or "").split()),
        dob=dob,
        mobile=digits(p.mobile)[-10:],
        pan=re.sub(r"\s", "", p.pan or "").upper(),
        customer_ids=uniq(re.sub(r"\s", "", c) for c in p.customer_ids),
        account_numbers=uniq(digits(a) for a in p.account_numbers),
        card_last4=uniq(digits(c)[-4:] for c in p.card_last4 if len(digits(c)) >= 4),
        formats=uniq(f.strip() for f in p.formats),
        passwords=uniq(p.passwords),
    )


def _values(p: Profile) -> dict[str, list[str]]:
    first = re.sub(r"[^A-Za-z]", "", (p.full_name.split() or [""])[0])
    v: dict[str, list[str]] = {}
    if first:
        n4 = first[:4]
        v.update(NAME4=[n4.upper()], name4=[n4.lower()], Name4=[n4.capitalize()],
                 FIRSTNAME=[first.upper()], firstname=[first.lower()])
    if p.dob:
        d = date.fromisoformat(p.dob)
        v.update(DDMM=[d.strftime("%d%m")], DDMMYY=[d.strftime("%d%m%y")],
                 DDMMYYYY=[d.strftime("%d%m%Y")], YYYY=[d.strftime("%Y")],
                 YYYYMMDD=[d.strftime("%Y%m%d")])
    if p.mobile:
        v.update(MOB=[p.mobile], MOB4=[p.mobile[-4:]], MOB5=[p.mobile[-5:]],
                 MOB6=[p.mobile[-6:]])
    if p.pan:
        v.update(PAN=[p.pan.upper()], pan=[p.pan.lower()])
    if p.customer_ids:
        v["CUSTID"] = list(p.customer_ids)
    if p.account_numbers:
        v["ACC"] = list(p.account_numbers)
        v["ACC4"] = list(dict.fromkeys(a[-4:] for a in p.account_numbers))
    if p.card_last4:
        v["CARD4"] = list(p.card_last4)
    return v


def expand(fmt: str, values: dict[str, list[str]]) -> list[str]:
    """Every password a format makes; [] if it needs a detail that isn't saved
    or names an unknown placeholder."""
    names = _PH.findall(fmt)
    if any(n not in values for n in names):
        return []
    out = []
    for combo in product(*(values[n] for n in names)):
        it = iter(combo)
        out.append(_PH.sub(lambda _m: next(it), fmt))
    return out


def candidates(p: Profile, learned: Optional[dict[str, int]] = None,
               typed: Optional[str] = None) -> list[tuple[str, str]]:
    """(label, password) in the order to try: no password, the one just typed,
    formats that worked before (most first), remembered passwords, the user's
    formats, then the common ones. Deduplicated, capped at MAX_CANDIDATES.
    Labels are safe to store/show; passwords are not."""
    values = _values(p)
    learned = learned or {}
    fmts = list(dict.fromkeys([*p.formats, *COMMON_FORMATS]))
    fmts.sort(key=lambda f: -learned.get(f, 0))              # stable: ties keep order
    seq: list[tuple[str, str]] = [("no password", "")]
    if typed:
        seq.append(("typed", typed))
    worked = [f for f in fmts if learned.get(f)]
    seq += [(f, pw) for f in worked for pw in expand(f, values)]
    seq += [("remembered password", pw) for pw in p.passwords]
    seq += [(f, pw) for f in fmts if not learned.get(f) for pw in expand(f, values)]
    seen, out = set(), []
    for label, pw in seq:
        if pw in seen:
            continue
        seen.add(pw)
        out.append((label, pw))
        if len(out) >= MAX_CANDIDATES:
            break
    return out


# ------------------------------------------------------------------ PDFs

def is_locked(pdf_bytes: bytes) -> bool:
    """True only if a password is needed to READ it (an owner-only/permissions
    password with an empty user password doesn't count)."""
    import pypdf
    try:
        r = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    except Exception:
        return False
    if not r.is_encrypted:
        return False
    try:
        return r.decrypt("") == pypdf.PasswordType.NOT_DECRYPTED
    except Exception:
        return True


def unlock(pdf_bytes: bytes, tries: Iterable[tuple[str, str]]) -> Optional[tuple[bytes, str]]:
    """(unlocked PDF bytes, label of what worked) or None. CPU-bound: call it off
    the event loop. The unlocked copy needs no password to open."""
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    if not reader.is_encrypted:
        return pdf_bytes, "not locked"
    for label, pw in tries:
        try:
            ok = reader.decrypt(pw)
        except Exception:
            continue
        if ok != pypdf.PasswordType.NOT_DECRYPTED:
            writer = pypdf.PdfWriter(clone_from=reader)
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue(), label
    return None


# ------------------------------------------------------------------ storage

class SecretsUnavailable(RuntimeError):
    """PDF_SECRETS_KEY missing/invalid: saving details is off."""


def _fernet():
    from cryptography.fernet import Fernet
    from app.core.config import get_settings
    key = (get_settings().pdf_secrets_key or "").strip()
    if not key:
        raise SecretsUnavailable("Saving statement passwords is off: PDF_SECRETS_KEY is not set "
                                 "in the backend environment.")
    try:
        return Fernet(key.encode())
    except Exception:
        raise SecretsUnavailable("PDF_SECRETS_KEY is not a valid key.") from None


def load(db, user_id: str) -> tuple[Profile, dict[str, int]]:
    """The user's saved details + learned format counts. Empty if none, or if
    they can't be decrypted (key changed) — never raises for a missing table."""
    try:
        rows = db.table("pdf_unlock_profiles").select("ciphertext,learned").eq(
            "user_id", user_id).limit(1).execute().data or []
    except Exception:
        return Profile(), {}
    if not rows:
        return Profile(), {}
    learned = rows[0].get("learned") or {}
    try:
        plain = _fernet().decrypt(rows[0]["ciphertext"].encode())
        return Profile.from_dict(json.loads(plain)), learned
    except Exception:
        return Profile(), learned


def save(db, user_id: str, profile: Profile, learned: Optional[dict[str, int]] = None) -> None:
    token = _fernet().encrypt(json.dumps(clean(profile).to_dict()).encode()).decode()
    row: dict[str, Any] = {"user_id": user_id, "ciphertext": token,
                           "updated_at": datetime.now(timezone.utc).isoformat()}
    if learned is not None:
        row["learned"] = learned
    exists = db.table("pdf_unlock_profiles").select("user_id").eq(
        "user_id", user_id).limit(1).execute().data
    if exists:
        db.table("pdf_unlock_profiles").update(row).eq("user_id", user_id).execute()
    else:
        db.table("pdf_unlock_profiles").insert(row).execute()


def forget(db, user_id: str) -> None:
    db.table("pdf_unlock_profiles").delete().eq("user_id", user_id).execute()


def record_success(db, user_id: str, label: str, typed: Optional[str] = None,
                   remember: bool = False) -> None:
    """Remember WHICH format worked (by name). A typed password is kept only if
    the user ticked "remember", and then only inside the encrypted blob."""
    profile, learned = load(db, user_id)
    is_format = label in COMMON_FORMATS or label in profile.formats
    if not is_format and not (remember and typed):
        return
    if is_format:
        learned = {**learned, label: int(learned.get(label, 0)) + 1}
    if remember and typed and typed not in profile.passwords:
        profile.passwords.append(typed)
    try:
        save(db, user_id, profile, learned)
    except SecretsUnavailable:
        if is_format:
            db.table("pdf_unlock_profiles").update({"learned": learned}).eq(
                "user_id", user_id).execute()


def _mask(s: str, keep: int = 2) -> str:
    return "•" * max(len(s) - keep, 2) + s[-keep:] if s else ""


def masked(profile: Profile, learned: dict[str, int]) -> dict[str, Any]:
    """What the browser may see: which details are set, never their values."""
    p = profile
    return {
        "name": f"{p.full_name[:1]}{'•' * 4}" if p.full_name else "",
        "dob_set": bool(p.dob),
        "mobile": _mask(p.mobile),
        "pan": _mask(p.pan, 1),
        "customer_ids": [_mask(c) for c in p.customer_ids],
        "account_numbers": [_mask(a, 4) for a in p.account_numbers],
        "card_last4": [f"••{c[-2:]}" for c in p.card_last4],
        "formats": list(p.formats),
        "remembered_passwords": len(p.passwords),
        "learned": dict(sorted(learned.items(), key=lambda kv: -int(kv[1]))),
    }
