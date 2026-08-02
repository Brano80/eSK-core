"""D-013 — the semantics of the amended contract value, derived from the source.

Settled 2026-07-21 by fetching all five crz.gov.sk contract pages in full. The
page carries TWO amounts and the dump maps both:

    amount_contract  = "Zmluvne dohodnutá čiastka"   (the agreed base)
    amount_total     = "Celková čiastka" AS OF dump_date  (a moving snapshot)

    identity:  Celková = Zmluvne dohodnutá + Σ dodatky   (signed)

It holds TO THE CENT on 4 of 5 contracts. The refuted plan formula was
`amount_total + Σ dodatky` — right about the operation, wrong about the BASE.
It looks correct whenever no amendment predates the dump, which is exactly the
trap: three of these five contracts are in that state.

Cronson 2024-099-118 leaves an unexplained residual of €334,406.33 that already
existed at dump time. It is kept in the fixture so no implementation can quietly
absorb it — a contract whose own page does not reconcile must be FLAGGED.
"""
import json
from pathlib import Path

import pytest  # noqa: F401

FIX = json.loads((Path(__file__).parent / "fixtures" / "dodatky" /
                  "known_totals.json").read_text(encoding="utf-8"))
C = FIX["contracts"]
CENT = 0.02          # one contract closes to 1 cent (rounding in the source)


def by_num(n):
    return next(x for x in C if x["contract_number"] == n)


def test_identity_holds_on_the_agreed_base():
    """Celková = Zmluvne dohodnutá + Σ dodatky, on every contract but the anomaly."""
    for c in C:
        got = c["zmluvne_dohodnuta"] + sum(c["dodatky"])
        if c["identity_holds"]:
            assert abs(got - c["celkova"]) < CENT, c["contract_number"]
        else:
            assert abs(got - c["celkova"]) > 1.0, (
                f"{c['contract_number']} now reconciles — re-check the fixture "
                "before treating it as an anomaly")


def test_the_refuted_base_is_wrong_where_an_amendment_predates_the_dump():
    """Cronson is the only fixture case whose dump already absorbed amendments."""
    c = by_num("2024-099-118")
    naive = c["dump_amount_total"] + sum(c["dodatky"])
    assert abs(naive - c["celkova"]) > 1.0
    # and the snapshot nature is visible: the dump total is the running total
    # from BEFORE the last amendment
    assert abs(c["dump_amount_total"] + c["dodatky"][-1] - c["celkova"]) < CENT


def test_the_refuted_base_looks_right_on_the_other_cases():
    """Documents why the wrong base survived review: it is exact three times."""
    ok = [c for c in C if c["dump_amount_total"] == c["dump_amount_contract"]]
    assert len(ok) >= 3
    for c in ok:
        if c["identity_holds"]:
            assert abs(c["dump_amount_total"] + sum(c["dodatky"])
                       - c["celkova"]) < CENT


def test_the_dump_total_is_never_the_final_truth():
    """The original finding still stands: amount_total is a lower bound."""
    assert all(abs(c["dump_amount_total"] - c["celkova"]) > 1.0 for c in C)
    down = [c["contract_number"] for c in C if c["celkova"] < c["dump_amount_total"]]
    assert len(down) == 2, f"amendments must be able to REDUCE the total; {down}"


def test_amount_effective_trusts_only_what_it_can_explain():
    """The four BARMO contracts follow `delta`; Cronson is explained by nothing
    and must therefore be REFUSED, not approximated."""
    from engine.dodatky import amount_effective
    for c in C:
        value, rule, conf = amount_effective(c["zmluvne_dohodnuta"], c["dodatky"],
                                             c["celkova"])
        if c["identity_holds"]:
            assert rule == "delta" and abs(value - c["celkova"]) < CENT
            assert 0 < conf < 1.0            # a rule is inferred, never certain
        else:
            assert value is None and conf is None, c["contract_number"]


def test_restatement_is_recognised_from_the_last_non_zero_amendment():
    """SAZP 3717731: 36 amendments whose amounts descend, Celkova = the last."""
    from engine.dodatky import amount_effective
    value, rule, conf = amount_effective(23990501.67,
                                         [23989860.52, 21405264.52, 18324335.90],
                                         18324335.90)
    assert value == 18324335.90 and rule == "restatement" and conf == 0.90


def test_a_stale_total_is_explained_but_still_refused():
    """ZSR 11798045: Celkova equals the base, the amendment is not in it. We can
    say WHY the number looks like that and still must not use it."""
    from engine.dodatky import amount_effective
    value, rule, conf = amount_effective(476532823.00, [454342823.00], 476532823.00)
    assert rule == "not_recomputed" and value is None and conf is None


def test_undisclosed_amendment_amounts_are_refused():
    from engine.dodatky import amount_effective
    value, rule, conf = amount_effective(100.0, [0.0, 0.0], 175.0)
    assert rule == "amounts_undisclosed" and value is None


def test_nothing_explained_means_no_answer_at_all():
    from engine.dodatky import amount_effective
    assert amount_effective(100.0, [5.0], 999.0) == (None, None, None)


def test_the_rejected_max_amendment_rule_is_not_present():
    """It would explain ~10 more contracts and has no mechanism. Fitting rules
    until coverage rises is how a wrong total gets published."""
    from engine import dodatky
    assert "max" not in " ".join(dodatky.VALUE_RULES)
    # a contract where ONLY the largest amendment matches must stay refused
    assert dodatky.amount_effective(10.0, [500.0, 3.0], 500.0)[0] is None
