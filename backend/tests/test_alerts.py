"""Alert detectors: they must catch what matters and stay quiet about the rest."""

import datetime

from app.services.alerts import detect

CATS = {"c-food": "Food & Dining", "c-health": "Health", "c-rent": "Rent", "c-other": "Other"}


def _tx(i, raw, amount, date, cat="c-food"):
    return {"id": f"t{i}", "raw_merchant": raw, "amount": amount, "date": date, "category_id": cat}


def _teas(start="2026-03-01", days=90, amount=40):
    """A realistic background: one small payment a day."""
    d0 = datetime.date.fromisoformat(start)
    return [_tx(f"bg{n}", "TEASTALL", amount, (d0 + datetime.timedelta(days=n)).isoformat())
            for n in range(days)]


def _run(txns, parties=None, obligations=None):
    return detect(txns, category_names=CATS, parties=parties or {}, obligations=obligations or [])


def _by(alerts, detector):
    return [a for a in alerts if a["detector"] == detector]


# ---------------------------------------------------------------- large payment


def test_large_one_off_is_raised_once_with_evidence():
    out = _by(_run(_teas() + [_tx(1, "BIGSHOP", 30000, "2026-05-20")]), "large_payment")
    assert len(out) == 1
    assert "30,000" in out[0]["title"] and "first time" in out[0]["body"]


def test_same_day_payments_to_one_payee_are_one_purchase():
    out = _by(_run(_teas() + [_tx(1, "JAIHIND", 17775, "2026-05-05"),
                              _tx(2, "JAIHIND", 10320, "2026-05-05")]), "large_payment")
    assert len(out) == 1
    assert out[0]["amount"] == 28095 and set(out[0]["transaction_ids"]) == {"t1", "t2"}


def test_big_but_normal_for_this_payee_is_quiet():
    txns = _teas() + [_tx(1, "GYM", 4000, "2026-03-05"), _tx(2, "GYM", 4000, "2026-04-05"),
                      _tx(3, "GYM", 4200, "2026-05-05")]
    # March is outside the window; April and May are normal for this payee.
    assert _by(_run(txns), "large_payment") == []


def test_scheduled_rent_is_never_a_large_payment():
    parties = {"LANDLORD": {"id": "cp-l", "name": "LANDLORD", "role": "landlord",
                            "role_status": "confirmed"}}
    txns = _teas() + [_tx(1, "LANDLORD", 10500, "2026-05-03", "c-rent")]
    assert _by(_run(txns, parties), "large_payment") == []


def test_old_history_outside_the_window_is_not_raised():
    # A six-month backlog upload must not raise six months of alerts.
    txns = _teas("2026-01-01", 150) + [_tx(1, "OLDBIG", 30000, "2026-01-10")]
    assert _by(_run(txns), "large_payment") == []


# ---------------------------------------------------------------- duplicates


def test_same_amount_same_payee_same_day_is_a_possible_duplicate():
    txns = _teas() + [_tx(1, "AMAZONINDIA", 1299, "2026-05-20"),
                      _tx(2, "AMAZONINDIA", 1299, "2026-05-20")]
    # Same day + same payee is grouped as one purchase for "large", but the
    # duplicate detector looks at the individual payments.
    dup = _by(_run(txns), "possible_duplicate")
    assert len(dup) == 1 and dup[0]["severity"] == 65


def test_small_repeats_are_not_duplicates():
    # Rs 52 twice is a normal day (tea, a split), not a double charge.
    txns = _teas() + [_tx(1, "FRIEND", 52, "2026-05-20"), _tx(2, "FRIEND", 52, "2026-05-20")]
    assert _by(_run(txns), "possible_duplicate") == []


def test_flatmate_repeats_are_not_duplicates():
    parties = {"PRAVESH": {"id": "cp-p", "name": "Pravesh", "role": "flatmate",
                           "role_status": "confirmed"}}
    txns = _teas() + [_tx(1, "PRAVESH", 500, "2026-05-20"), _tx(2, "PRAVESH", 500, "2026-05-20")]
    assert _by(_run(txns, parties), "possible_duplicate") == []


# ---------------------------------------------------------------- rent covered


def _rent_setup(extra_rows=()):
    parties = {
        "SATHISH": {"id": "cp-s", "name": "Sathish", "role": "landlord", "role_status": "confirmed"},
        "RAJESH": {"id": "cp-r", "name": "Rajesh", "role": "landlord", "role_status": "confirmed"},
        "PRAVESH": {"id": "cp-p", "name": "Pravesh", "role": "flatmate", "role_status": "confirmed"},
    }
    obligations = [{"counterparty_id": "cp-s", "expected_amount": 10500, "expected_day": 3,
                    "label": "Rent (your share)"}]
    txns = _teas("2026-03-20", 90) + [
        _tx("r1", "SATHISH", 10500, "2026-04-03", "c-rent"),
        _tx("r2", "SATHISH", 10500, "2026-05-03", "c-rent"),
        _tx("r3", "RAJESH", 10500, "2026-05-03", "c-rent"),
        *extra_rows,
    ]
    return txns, parties, obligations


def test_rent_cover_is_not_judged_before_the_repayment_window_closes():
    # Data ends 31 May; a repayment could still arrive until mid-June.
    txns, parties, obs = _rent_setup()
    txns = [t for t in txns if t["date"] <= "2026-05-31"]
    assert _by(_run(txns, parties, obs), "rent_covered") == []


def test_paying_a_flatmates_share_raises_one_alert_naming_them():
    txns, parties, obs = _rent_setup()
    out = _by(_run(txns, parties, obs), "rent_covered")
    assert len(out) == 1
    a = out[0]
    assert a["amount"] == 10500 and "Pravesh" in a["body"] and "21,000" in a["body"]


def test_repayment_from_the_flatmate_settles_it():
    txns, parties, obs = _rent_setup([_tx("back", "PRAVESH", -10500, "2026-05-12", "c-other")])
    assert _by(_run(txns, parties, obs), "rent_covered") == []


def test_normal_rent_month_is_quiet():
    txns, parties, obs = _rent_setup()
    txns = [t for t in txns if t["id"] != "tr3"]
    assert _by(_run(txns, parties, obs), "rent_covered") == []


# ---------------------------------------------------------------- missed commitment


def test_missed_rent_is_raised_only_when_the_data_covers_the_due_date():
    parties = {"SATHISH": {"id": "cp-s", "name": "Sathish", "role": "landlord",
                           "role_status": "confirmed"}}
    obs = [{"counterparty_id": "cp-s", "expected_amount": 10500, "expected_day": 3,
            "label": "Rent"}]
    base = _teas("2026-03-01", 75) + [_tx("r1", "SATHISH", 10500, "2026-03-03", "c-rent"),
                                      _tx("r2", "SATHISH", 10500, "2026-04-03", "c-rent")]
    # Data ends 14 May: May's rent (due 3rd + 7 days grace) is covered and missing.
    out = _by(_run(base, parties, obs), "missed_commitment")
    assert [a["title"] for a in out] == ["No Rent payment found for May 2026"]
    # Data ending 5 May doesn't cover the grace period yet: no alert.
    short = [t for t in base if t["date"] <= "2026-05-05"]
    assert _by(_run(short, parties, obs), "missed_commitment") == []


# ---------------------------------------------------------------- category spike


def test_category_spike_against_real_months():
    txns = _teas("2026-02-01", 120, amount=100)
    txns += [_tx(f"h{n}", "CHEMIST", 900, f"2026-05-{n + 1:02d}", "c-health") for n in range(10)]
    txns += [_tx("hm", "CHEMIST", 500, "2026-03-10", "c-health"),
             _tx("ha", "CHEMIST", 500, "2026-04-10", "c-health")]
    out = _by(_run(txns), "category_spike")
    assert len(out) == 1 and "Health" in out[0]["title"]


def test_stable_fingerprints():
    txns = _teas() + [_tx(1, "BIGSHOP", 30000, "2026-05-20")]
    assert [a["fingerprint"] for a in _run(txns)] == [a["fingerprint"] for a in _run(txns)]


def test_unlinked_repayment_is_pointed_at_not_assumed():
    txns, parties, obs = _rent_setup([_tx("bk", "PRAVESH RANJAN T", -10500, "2026-05-14", "c-other")])
    out = _by(_run(txns, parties, obs), "rent_covered")
    assert len(out) == 1
    assert "Possible repayment: ₹10,500 from PRAVESH RANJAN T on 14 May" in out[0]["body"]


def test_a_recorded_split_is_a_fact_not_an_alert():
    txns, parties, obs = _rent_setup()
    out = detect(txns, category_names=CATS, parties=parties, obligations=obs,
                 ledger_tx_ids={"tr3"})
    assert _by(out, "rent_covered") == []
