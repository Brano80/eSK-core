"""Estimator spike tests — the spike success criteria, verbatim:
converges, respects locks, yields sensible uncertainty bands, on test data
that deliberately includes structural zeros, negative flows, and pinned
cells — via a sparse solver."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine.balance import (InfeasibleError, solve_gras,  # noqa: E402
                            uncertainty_bands)


def small_problem():
    """3 sectors, one NEGATIVE prior flow, one structural zero, one lock.
    Rows/cols: A, B, C. Structural zero: (A,C) absent. Lock: (B,A)=30.
    """
    prior = {("A", "A"): 10.0, ("A", "B"): 60.0,
             ("B", "B"): 20.0, ("B", "C"): 45.0,
             ("C", "A"): 25.0, ("C", "B"): -5.0, ("C", "C"): 30.0}
    locked = {("B", "A"): 30.0}
    rows = {"A": 80.0, "B": 100.0, "C": 55.0}
    cols = {"A": 70.0, "B": 80.0, "C": 85.0}
    return prior, rows, cols, locked


def test_converges_and_margins_hold_to_gate_precision():
    prior, rows, cols, locked = small_problem()
    res = solve_gras(prior, rows, cols, locked, atol=1e-9)
    assert res.converged, f"did not converge: residual {res.max_residual}"
    # verify margins independently, at gate-grade tolerance
    for i, target in rows.items():
        got = sum(res.value((i, j)) for j in ("A", "B", "C"))
        assert abs(got - target) < 1e-6, (i, got, target)
    for j, target in cols.items():
        got = sum(res.value((i, j)) for i in ("A", "B", "C"))
        assert abs(got - target) < 1e-6, (j, got, target)


def test_locks_untouched_zeros_stay_zero_negatives_stay_negative():
    prior, rows, cols, locked = small_problem()
    res = solve_gras(prior, rows, cols, locked)
    assert res.value(("B", "A")) == 30.0            # lock verbatim
    assert ("B", "A") not in res.cells              # and not re-estimated
    assert ("A", "C") not in res.cells              # structural zero absent
    assert res.value(("A", "C")) == 0.0
    assert res.value(("C", "B")) < 0.0              # sign preserved


def test_gdp_scale_relative_tolerance():
    """Same problem in euros at GDP scale — relative tol must carry it."""
    prior, rows, cols, locked = small_problem()
    f = 1.0e9
    res = solve_gras({c: v * f for c, v in prior.items()},
                     {k: v * f for k, v in rows.items()},
                     {k: v * f for k, v in cols.items()},
                     {c: v * f for c, v in locked.items()})
    assert res.converged
    assert res.max_residual < 1e-9 * 100e9 + 1e-6   # ~gate: 1e-9 of scale


def test_inconsistent_grand_totals_raise():
    prior, rows, cols, locked = small_problem()
    rows_bad = dict(rows, A=rows["A"] + 7.0)
    with pytest.raises(InfeasibleError, match="grand totals"):
        solve_gras(prior, rows_bad, cols, locked)


def test_infeasible_row_is_located_not_hidden():
    """A row with a required total but no free mass must be NAMED."""
    prior = {("A", "A"): 10.0}
    rows = {"A": 10.0, "B": 5.0}
    cols = {"A": 15.0}
    with pytest.raises(InfeasibleError, match="row 'B'"):
        solve_gras(prior, rows, cols)


def test_uncertainty_bands_zero_for_locked_positive_for_estimated():
    prior, rows, cols, locked = small_problem()
    bands = uncertainty_bands(prior, rows, cols, locked, k=20, noise=0.02,
                              seed=42)
    lo, mid, hi = bands[("B", "A")]
    assert lo == mid == hi == 30.0                  # observed is observed
    lo, mid, hi = bands[("A", "B")]
    assert lo < mid < hi                            # estimated has real width
    point = solve_gras(prior, rows, cols, locked).cells[("A", "B")]
    assert lo < point < hi                          # point sits inside band


def test_sparse_scale_500x500():
    """Moderate-scale sanity inside the test suite (full bench separate):
    500x500, ~5k nnz, structural sparsity >98%."""
    import random
    rng = random.Random(7)
    n = 500
    prior = {}
    for _ in range(5000):
        i, j = rng.randrange(n), rng.randrange(n)
        prior[(i, j)] = rng.uniform(1.0, 100.0)
    rows = {i: 0.0 for i in range(n)}
    cols = {j: 0.0 for j in range(n)}
    for (i, j), v in prior.items():
        rows[i] += v * rng.uniform(0.9, 1.1)
        cols[j] += v
    # rescale cols so grand totals agree exactly
    f = sum(rows.values()) / sum(cols.values())
    cols = {j: v * f for j, v in cols.items()}
    res = solve_gras(prior, rows, cols, atol=1e-4)
    assert res.converged, res.max_residual
    assert len(res.cells) == len(prior)
