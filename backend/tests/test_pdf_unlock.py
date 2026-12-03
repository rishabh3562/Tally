"""Locked statements open themselves from details the user saved — per user,
encrypted, and no password or detail ever leaks into stats, logs or responses."""

import io
from pathlib import Path

import pypdf
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.api import pdf_unlock as api
from app.api import uploads
from app.core.config import get_settings
from app.services import pdf_unlock as svc
from tests.test_counterparties_isolation import _FakeDB

FIX = Path(__file__).parent / "fixtures"
NAME, DOB, MOBILE = "Rishabh Kumar", "1999-01-31", "+91 98765 43210"
SECRET_BITS = ["Rishabh", "1999", "3101", "98765", "43210", "rish3101", "ABCDE1234F"]


def _locked(password: str) -> bytes:
    r = pypdf.PdfReader(io.BytesIO((FIX / "blank_scan.pdf").read_bytes()))
    w = pypdf.PdfWriter(clone_from=r)
    w.encrypt(user_password=password, owner_password="owner-only-" + password,
              algorithm="AES-256")
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(get_settings(), "pdf_secrets_key", Fernet.generate_key().decode())


def _db():
    return _FakeDB({"pdf_unlock_profiles": [], "processing_jobs": [], "transactions": [],
                    "categories": [], "learning_records": []})


def _profile(**kw):
    base = dict(full_name=NAME, dob=DOB, mobile=MOBILE, pan="abcde1234f")
    return svc.clean(svc.Profile(**{**base, **kw}))


# ------------------------------------------------------------ candidates

def test_formats_expand_from_details():
    pws = dict((pw, label) for label, pw in svc.candidates(_profile()))
    assert pws["RISH3101"] == "{NAME4}{DDMM}" and pws["rish3101"] == "{name4}{DDMM}"
    assert pws["43210310199"] == "{MOB5}{DDMMYY}"
    assert pws["ABCDE1234F"] == "{PAN}"
    assert "{CUSTID}" not in pws.values()            # no customer id saved -> not tried


def test_order_dedupe_cap_and_learned_first():
    p = _profile(formats=["{NAME4}@{YYYY}"], passwords=["literal-1"])
    c = svc.candidates(p, learned={"{MOB5}{DDMMYY}": 3}, typed="typed-1")
    labels = [label for label, _ in c]
    assert labels[:3] == ["no password", "typed", "{MOB5}{DDMMYY}"]
    assert labels.index("remembered password") < labels.index("{NAME4}@{YYYY}") \
        < labels.index("{CUSTID}{DDMM}" if "{CUSTID}{DDMM}" in labels else "{NAME4}{DDMM}")
    assert len({pw for _, pw in c}) == len(c)
    many = _profile(customer_ids=[str(i) * 6 for i in range(20)],
                    card_last4=[f"{i:04d}" for i in range(20)],
                    formats=["{CUSTID}{CARD4}", "{CARD4}{CUSTID}", "{CUSTID}-{CARD4}"])
    assert len(svc.candidates(many)) == svc.MAX_CANDIDATES


def test_owner_only_password_is_not_locked():
    r = pypdf.PdfReader(io.BytesIO((FIX / "blank_scan.pdf").read_bytes()))
    w = pypdf.PdfWriter(clone_from=r)
    w.encrypt(user_password="", owner_password="perm-only")
    out = io.BytesIO()
    w.write(out)
    assert not svc.is_locked(out.getvalue())
    assert svc.is_locked(_locked("x1"))


# ------------------------------------------------------------ storage

async def test_details_are_encrypted_masked_and_per_user(key):
    db = _db()
    view = await api.update_profile(api.ProfileUpdate(full_name=NAME, dob=DOB, mobile=MOBILE,
                                                      pan="abcde1234f", customer_ids=["77001234"]),
                                    user_id="A", db=db)
    stored = repr(db.store["pdf_unlock_profiles"])
    shown = repr(view["profile"])
    for bit in SECRET_BITS + ["77001234"]:
        assert bit not in stored and bit not in shown
    assert view["profile"]["mobile"].endswith("10") and view["profile"]["dob_set"]
    # B sees nothing of A's.
    assert (await api.get_profile(user_id="B", db=db))["profile"]["dob_set"] is False
    await api.forget_profile(user_id="A", db=db)
    assert db.store["pdf_unlock_profiles"] == []


async def test_saving_is_refused_without_a_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "pdf_secrets_key", "")
    with pytest.raises(HTTPException) as e:
        await api.update_profile(api.ProfileUpdate(full_name=NAME), user_id="A", db=_db())
    assert e.value.status_code == 503


async def test_a_bad_format_is_refused(key):
    with pytest.raises(HTTPException) as e:
        await api.update_profile(api.ProfileUpdate(formats=["{NOPE}12"]), user_id="A", db=_db())
    assert e.value.status_code == 400


# ------------------------------------------------------------ unlocking

async def test_import_opens_a_locked_pdf_from_saved_details_only_for_its_owner(key, monkeypatch):
    db = _db()
    svc.save(db, "A", _profile())
    updates = []
    monkeypatch.setattr(uploads, "get_supabase_client", lambda: db)
    monkeypatch.setattr(uploads, "archive_statement", lambda *a, **k: None)
    monkeypatch.setattr(uploads, "_update_job", lambda db_, job_id, **f: updates.append(f))
    locked = _locked("rish3101")                     # {name4}{DDMM}

    await uploads._run_ingestion("j1", "A", "acc", "pdf", "AUTO", locked)
    last = updates[-1]
    assert last["error"] != "password_required"      # opened (then: a scan, no text)
    assert last["stats"]["unlocked_with"] == "{name4}{DDMM}"
    assert svc.load(db, "A")[1] == {"{name4}{DDMM}": 1}          # learned, by name only

    await uploads._run_ingestion("j2", "B", "acc", "pdf", "AUTO", locked)
    assert updates[-1]["error"] == "password_required"           # B can't use A's details
    for bit in SECRET_BITS:
        assert bit not in repr(updates)


async def test_typed_password_can_be_remembered_and_download_is_unlocked(key):
    db = _db()

    class _Upload:
        filename = 'Stmt"\r\nX: 1.pdf'

        def __init__(self, data):
            self._d = data

        async def read(self):
            return self._d

    locked = _locked("Weird#Pass9")
    resp = await api.unlock_pdf(_Upload(locked), password="Weird#Pass9", remember=True,
                                user_id="A", db=db)
    assert not pypdf.PdfReader(io.BytesIO(resp.body)).is_encrypted
    assert "\n" not in resp.headers["content-disposition"]
    assert "Weird#Pass9" not in repr(db.store["pdf_unlock_profiles"])   # encrypted
    # Next time it opens with nothing typed.
    again = await api.unlock_pdf(_Upload(locked), password=None, remember=False,
                                 user_id="A", db=db)
    assert again.headers["x-unlocked-with"] == "remembered password"
    with pytest.raises(HTTPException) as e:
        await api.unlock_pdf(_Upload(_locked("other")), password=None, remember=False,
                             user_id="A", db=db)
    assert e.value.status_code == 422 and e.value.detail["code"] == "password_required"
