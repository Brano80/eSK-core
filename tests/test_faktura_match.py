"""Payment -> contract matcher. Pure-function tests, no DB.

The design was fixed by a spike on the live register: the direct zmluva_id join
is dead, party-pair resolves 56% cleanly, the rest need amount+date or are
refused. These tests pin the refusal discipline, which is the whole point — a
payment that cannot be placed on one contract must get no link, not a guess.
"""
from engine import faktura_match as fm


def inv(**kw):
    base = {"faktura_uid": "36065340|X", "objednavatel_ico": "36065340",
            "dodavatel_ico": "36631124", "hodnota_eur": 350.60,
            "datum_uhrady": "2025-04-24"}
    return {**base, **kw}


def con(crz_id, amount=None, flag="ok", signed="2024-01-01"):
    return {"crz_id": crz_id, "amount_total": amount, "amount_flag": flag,
            "date_signed": signed}


def test_a_unique_pair_resolves():
    r = fm.resolve(inv(), [con(111, 100000)])
    assert r["crz_id"] == 111 and r["method"] == "pair_unique"
    assert r["confidence"] == 0.90 and r["n_candidates"] == 1


def test_no_contract_for_the_pair_is_a_stated_non_answer():
    r = fm.resolve(inv(), [])
    assert r["crz_id"] is None and r["method"] == "none"
    assert r["confidence"] is None


def test_amount_and_date_break_a_tie_to_exactly_one():
    cands = [con(1, 1_000_000, signed="2024-01-01"),
             con(2, 100, signed="2024-01-01"),        # too small to hold 350.60
             con(3, 1_000_000, signed="2025-12-31")]  # signed after payment
    r = fm.resolve(inv(), cands)
    assert r["crz_id"] == 1 and r["method"] == "pair_amount_date"
    assert r["confidence"] == 0.75 and r["n_candidates"] == 3


def test_still_ambiguous_after_the_tiebreak_is_refused():
    cands = [con(1, 1_000_000), con(2, 2_000_000)]     # both plausible
    r = fm.resolve(inv(), cands)
    assert r["crz_id"] is None and r["method"] == "none"
    assert "2 of 2" in r["evidence"]


def test_untrusted_amounts_are_never_a_candidate():
    """The €230bn garbage rows must not become a match by surviving the filter."""
    cands = [con(1, 2.3e11, flag="huge"), con(2, 500000, flag="ok")]
    r = fm.resolve(inv(), cands)
    assert r["crz_id"] == 2 and r["method"] == "pair_amount_date"


def test_a_payment_larger_than_every_contract_is_refused():
    big = inv(hodnota_eur=9_000_000)
    cands = [con(1, 100000), con(2, 200000)]
    r = fm.resolve(big, cands)
    assert r["method"] == "none" and "filtered out" in r["evidence"]


def test_confidence_is_never_certain():
    r = fm.resolve(inv(), [con(111, 100000)])
    assert 0 < r["confidence"] < 1.0


def test_a_missing_payment_date_does_not_crash_the_date_filter():
    r = fm.resolve(inv(datum_uhrady=None),
                   [con(1, 1_000_000), con(2, 100)])
    assert r["crz_id"] == 1          # amount alone still resolves it
