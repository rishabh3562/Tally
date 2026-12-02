"""The ontology layer's pure functions: identity, kind, role and obligation suggestions.

Every suggestion must come from evidence (money flow, cadence, a category the user
chose) — never from what a name sounds like.
"""

from app.services.ontology import (
    build_profiles,
    counterparty_key,
    suggest_kind,
    suggest_obligation,
    suggest_role,
)

CATS = {"c-rent": "Rent", "c-food": "Food & Dining", "c-other": "Other"}


def _tx(raw, amount, date, cat="c-other"):
    return {"raw_merchant": raw, "amount": amount, "date": date, "category_id": cat}


def _profile(rows):
    profiles = build_profiles(rows, CATS)
    assert len(profiles) == 1, profiles.keys()
    return next(iter(profiles.values()))


# ---------------------------------------------------------------- identity


def test_spacing_variants_are_one_party():
    assert counterparty_key("OM TRIPATHI") == counterparty_key("OMTRIPATHI")
    assert counterparty_key("Mahesh Barapatre") == counterparty_key("MaheshBarapatre")


def test_brand_spellings_are_one_party():
    assert counterparty_key("AVENUESUPERMARTSLTD") == counterparty_key("DMART") == "DMART"
    assert counterparty_key("AmazonIndia") == counterparty_key("AmazonPayonDelivery")


def test_different_people_stay_apart():
    assert counterparty_key("SATHISHREDDYVADICHERLA") != counterparty_key("VADICHARLARAJESHREDDY")


def test_display_name_prefers_spaced_spelling_and_brand():
    p = _profile([_tx("OMTRIPATHI", 100, "2026-04-01"), _tx("OMTRIPATHI", 50, "2026-04-02"),
                  _tx("OM TRIPATHI", 52, "2026-05-01")])
    assert p["name"] == "OM TRIPATHI"
    assert p["count_out"] == 3
    d = _profile([_tx("AVENUESUPERMARTSLTD", 500, "2026-05-20")])
    assert d["name"] == "DMart"


# ---------------------------------------------------------------- kind


def test_business_needs_positive_evidence():
    assert suggest_kind(_profile([_tx("AVENUESUPERMARTSLTD", 1, "2026-05-01")])) == "business"
    assert suggest_kind(_profile([_tx("OFKCOOPERATIVESOCIETYLTD", 1, "2026-05-01")])) == "business"
    assert suggest_kind(_profile([_tx("VISHALHOSIERY", 1, "2026-05-01")])) == "business"


def test_a_bare_name_is_unknown_not_person():
    # Could be a person or a one-man shop — only the user knows.
    assert suggest_kind(_profile([_tx("PriyaPandey", 30000, "2026-04-08")])) == "unknown"
    assert suggest_kind(_profile([_tx("JAIHIND", 17775, "2026-04-05")])) == "unknown"


# ---------------------------------------------------------------- role


def test_landlord_comes_from_the_users_rent_category():
    p = _profile([_tx("SATHISHREDDYVADICHERLA", 10500, "2026-04-03", "c-rent")])
    role, evidence = suggest_role(p, "unknown")
    assert role == "landlord"
    assert "Rent" in evidence


def test_two_way_money_suggests_friend_or_flatmate():
    p = _profile([_tx("AnujSharma", 262, "2026-04-10"), _tx("AnujSharma", -500, "2026-04-20")])
    role, evidence = suggest_role(p, "unknown")
    assert role == "friend_or_flatmate"
    assert "₹262" in evidence and "₹500" in evidence


def test_many_small_payments_suggest_regular_vendor():
    rows = [_tx("MOHANLALSHARMA", 212, f"2026-04-{d:02d}") for d in range(1, 11)]
    role, _ = suggest_role(_profile(rows), "unknown")
    assert role == "regular_vendor"


def test_no_evidence_no_role():
    assert suggest_role(_profile([_tx("SOURABHSHRIVASTAV", 5000, "2026-04-26")]), "unknown") is None


def test_businesses_are_not_given_personal_roles():
    p = _profile([_tx("AmazonIndia", 400, "2026-04-01"), _tx("AmazonIndia", -400, "2026-04-05")])
    assert suggest_role(p, "business") is None


# ---------------------------------------------------------------- obligation


def test_rent_two_months_same_day_same_amount():
    p = _profile([_tx("SATHISHREDDYVADICHERLA", 10500, "2026-04-03", "c-rent"),
                  _tx("SATHISHREDDYVADICHERLA", 10500, "2026-05-03", "c-rent")])
    ob = suggest_obligation(p)
    assert ob["expected_amount"] == 10500
    assert ob["expected_day"] == 3
    assert "Apr 2026" in ob["evidence"] and "May 2026" in ob["evidence"]


def test_one_month_is_not_an_obligation():
    assert suggest_obligation(_profile([_tx("X", 10500, "2026-04-03")])) is None


def test_varying_amounts_are_not_an_obligation():
    p = _profile([_tx("X", 10500, "2026-04-03"), _tx("X", 6000, "2026-05-03")])
    assert suggest_obligation(p) is None


def test_drifting_day_is_not_an_obligation():
    p = _profile([_tx("X", 1000, "2026-04-03"), _tx("X", 1000, "2026-05-18")])
    assert suggest_obligation(p) is None


def test_month_end_wraparound_counts_as_same_day():
    p = _profile([_tx("X", 1000, "2026-03-30"), _tx("X", 1000, "2026-05-02")])
    assert suggest_obligation(p) is not None


def test_tiny_amounts_are_ignored():
    p = _profile([_tx("X", 20, "2026-04-03"), _tx("X", 20, "2026-05-03")])
    assert suggest_obligation(p) is None


def test_sub_brand_with_its_own_category_is_its_own_party():
    # Instamart is groceries, Swiggy is meals — one decision mustn't re-file both.
    assert counterparty_key("SWIGGYINSTAMART") == counterparty_key("SWIGGYINSTAMARTPRIVATELIMITED")
    assert counterparty_key("SWIGGYINSTAMART") != counterparty_key("Swiggy")
    assert counterparty_key("BundlTechnologiespvtLtd") == counterparty_key("Swiggy")


# ---------------------------------------------------------------- rent pattern

from app.services.ontology import detect_rent_like  # noqa: E402


def _profiles(rows):
    return build_profiles(rows, CATS)


def test_same_amount_to_two_payees_early_in_month_is_rent():
    # The real May 2026 case: Rs 10,500 to two landlord-family members on the 3rd.
    ps = _profiles([_tx("SATHISHREDDYVADICHERLA", 10500, "2026-05-03"),
                    _tx("VADICHARLARAJESHREDDY", 10500, "2026-05-03")])
    rent = detect_rent_like(ps)
    assert set(rent) == {"SATHISHREDDYVADICHERLA", "VADICHARLARAJESHREDDY"}
    assert "same day" in rent["SATHISHREDDYVADICHERLA"]
    assert "VADICHARLARAJESHREDDY" in rent["SATHISHREDDYVADICHERLA"]


def test_same_payee_early_in_two_months_is_rent():
    rent = detect_rent_like(_profiles([_tx("X", 10500, "2026-04-03"), _tx("X", 10500, "2026-05-02")]))
    assert "Apr 2026" in rent["X"] and "May 2026" in rent["X"]


def test_rent_pattern_suggests_landlord_without_any_rent_category():
    ps = _profiles([_tx("A", 9000, "2026-06-01"), _tx("B", 9000, "2026-06-04")])
    rent = detect_rent_like(ps)
    role, evidence = suggest_role(ps["A"], "unknown", rent.get("A"))
    assert role == "landlord" and "usually rent" in evidence


def test_rent_category_and_pattern_both_cited():
    ps = _profiles([_tx("A", 9000, "2026-06-01", "c-rent"), _tx("B", 9000, "2026-06-02")])
    role, evidence = suggest_role(ps["A"], "unknown", detect_rent_like(ps).get("A"))
    assert role == "landlord" and "filed under Rent" in evidence and "usually rent" in evidence


def test_not_rent_after_day_five():
    ps = _profiles([_tx("A", 10500, "2026-05-08"), _tx("B", 10500, "2026-05-08")])
    assert detect_rent_like(ps) == {}


def test_not_rent_when_amounts_differ():
    ps = _profiles([_tx("A", 10500, "2026-05-03"), _tx("B", 6000, "2026-05-03")])
    assert detect_rent_like(ps) == {}


def test_not_rent_when_far_apart_to_different_payees():
    ps = _profiles([_tx("A", 10500, "2026-04-03"), _tx("B", 10500, "2026-05-03")])
    assert detect_rent_like(ps) == {}


def test_small_amounts_are_not_rent():
    ps = _profiles([_tx("A", 500, "2026-05-01"), _tx("B", 500, "2026-05-01")])
    assert detect_rent_like(ps) == {}


def test_businesses_are_never_rent():
    # A bill paid on the 2nd to a company is not rent, however regular.
    ps = _profiles([_tx("AIRTELBROADBANDLTD", 4000, "2026-04-02"),
                    _tx("AIRTELBROADBANDLTD", 4000, "2026-05-02")])
    assert detect_rent_like(ps) == {}


def test_a_payee_filed_under_another_category_is_not_a_landlord():
    # Real false positive: JAIHIND (furniture, filed Shopping) Rs 10,320 on the
    # 5th, two days after Rs 10,500 rent.
    cats = {**CATS, "c-shop": "Shopping"}
    ps = build_profiles([_tx("SATHISH", 10500, "2026-04-03", "c-rent"),
                         _tx("JAIHIND", 10500, "2026-04-05", "c-shop")], cats)
    assert "JAIHIND" not in detect_rent_like(ps)


def test_close_but_different_amounts_are_not_the_same_rent():
    ps = _profiles([_tx("A", 10500, "2026-04-03"), _tx("B", 10320, "2026-04-05")])
    assert detect_rent_like(ps) == {}
