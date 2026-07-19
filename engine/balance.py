"""Sparse GRAS matrix balancing with observed-cell locks — the estimator spike.

THE component marked as the core technical risk of the micro↔macro
thesis: given a PRIOR matrix (what we already believe — mirrored cells, last
period's balanced matrix), ROW/COLUMN TOTALS (sectoral accounts), OBSERVED
cells (locked, never adjusted) and STRUCTURAL ZEROS (absent cells), solve for
the full consistent matrix.

Method: GRAS (Junius–Oosterhaven 2003, Temurshoev et al. 2013 form) — the
generalized biproportional method for SIGNED matrices. It is exactly the
minimum-cross-entropy adjustment of the prior subject to the margins, which
is the provenance ethos in math: "the estimate closest to what we already
believe that satisfies every accounting constraint, touching observed cells
not at all."

    x_ij = r_i * p_ij * s_j  -  n_ij / (r_i * s_j)
    where p_ij = max(prior_ij, 0), n_ij = max(-prior_ij, 0)

Vanilla RAS is NOT used — it false-fails on negatives, zeros and locks
(see the spike scoping notes).

Implementation notes:
  * Sparse throughout: dict[(row, col)] -> float. No dense arrays; pure
    stdlib. Per-iteration cost O(nnz).
  * Locks are removed from the free problem; their sums are subtracted from
    the margins before balancing. They come back verbatim in the result.
  * Structural zeros are simply ABSENT cells — GRAS never invents mass where
    the prior has none.
  * Every solved free cell is 'balance-estimated' by definition; the caller
    stamps provenance. Locked cells keep their original provenance.
  * Uncertainty: margin-perturbation resampling (re-solve under jittered
    totals) -> per-cell percentile bands. Locked cells get zero-width bands.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Dict, Hashable, Tuple

Cell = Tuple[Hashable, Hashable]


class InfeasibleError(ValueError):
    """Margins cannot be met given the prior's support + locks. The message
    says WHERE — an infeasibility is a data finding, not a numerical bug."""


@dataclass
class BalanceResult:
    cells: Dict[Cell, float]          # free cells, solved ('balance-estimated')
    locked: Dict[Cell, float]         # observed cells, untouched
    iterations: int = 0
    converged: bool = False
    max_residual: float = 0.0
    r: Dict[Hashable, float] = field(default_factory=dict)
    s: Dict[Hashable, float] = field(default_factory=dict)

    def value(self, cell: Cell) -> float:
        return self.locked.get(cell, self.cells.get(cell, 0.0))


def _tol(scale: float, atol: float, rtol: float) -> float:
    return atol + rtol * max(1.0, abs(scale))


def _mult(total: float, p: float, n: float, axis: str, key) -> float:
    """Solve  p*m - n/m = total  for m > 0 (the GRAS multiplier update)."""
    if p > 0.0:
        return (total + math.sqrt(total * total + 4.0 * p * n)) / (2.0 * p)
    if n > 0.0:
        if total >= 0.0:
            raise InfeasibleError(
                f"{axis} {key!r}: only negative prior mass but required "
                f"total {total:.6g} >= 0")
        return -n / total
    return 1.0                        # no mass on this line at all


def solve_gras(prior: Dict[Cell, float],
               row_totals: Dict[Hashable, float],
               col_totals: Dict[Hashable, float],
               locked: Dict[Cell, float] | None = None,
               atol: float = 1e-6, rtol: float = 1e-9,
               max_iter: int = 2000) -> BalanceResult:
    """Balance the free cells of `prior` to meet the margins, locks untouched.

    Margins are the FULL totals (including what locked cells contribute);
    the lock sums are netted out here. Structural zeros = cells absent from
    `prior`. Raises InfeasibleError with a location when no solution exists.
    """
    locked = dict(locked or {})

    # net locks out of the margins; free problem sees adjusted totals
    u = dict(row_totals)
    v = dict(col_totals)
    for (i, j), val in locked.items():
        if i in u:
            u[i] -= val
        if j in v:
            v[j] -= val

    scale = max((abs(x) for x in list(row_totals.values())
                 + list(col_totals.values())), default=1.0)
    tol = _tol(scale, atol, rtol)

    # grand totals must agree (accounting identity on the full problem)
    su, sv = sum(u.values()), sum(v.values())
    if abs(su - sv) > tol:
        raise InfeasibleError(
            f"grand totals disagree after netting locks: rows {su:.6g} "
            f"vs cols {sv:.6g} (diff {su - sv:.6g}, tol {tol:.3g})")

    # split signed prior; free cells only
    P: Dict[Cell, float] = {}
    N: Dict[Cell, float] = {}
    for cell, a in prior.items():
        if cell in locked or a == 0.0:
            continue
        (P if a > 0.0 else N)[cell] = abs(a)

    rows_with_mass = {i for (i, _) in P} | {i for (i, _) in N}
    cols_with_mass = {j for (_, j) in P} | {j for (_, j) in N}
    for i, ui in u.items():
        if abs(ui) > tol and i not in rows_with_mass:
            raise InfeasibleError(
                f"row {i!r}: required total {ui:.6g} but prior has no free "
                f"mass there (structural zeros / all cells locked)")
    for j, vj in v.items():
        if abs(vj) > tol and j not in cols_with_mass:
            raise InfeasibleError(
                f"col {j!r}: required total {vj:.6g} but prior has no free "
                f"mass there")

    r = {i: 1.0 for i in rows_with_mass}
    s = {j: 1.0 for j in cols_with_mass}

    def residual() -> float:
        row_sum = {i: 0.0 for i in rows_with_mass}
        col_sum = {j: 0.0 for j in cols_with_mass}
        for (i, j), p in P.items():
            x = r[i] * p * s[j]
            row_sum[i] += x
            col_sum[j] += x
        for (i, j), n in N.items():
            x = -n / (r[i] * s[j])
            row_sum[i] += x
            col_sum[j] += x
        worst = 0.0
        for i in rows_with_mass:
            worst = max(worst, abs(row_sum[i] - u.get(i, 0.0)))
        for j in cols_with_mass:
            worst = max(worst, abs(col_sum[j] - v.get(j, 0.0)))
        return worst

    it = 0
    res = residual()
    while res > tol and it < max_iter:
        # column sweep: accumulate p~_j = Σ_i p_ij r_i ; n~_j = Σ_i n_ij / r_i
        cp = {j: 0.0 for j in cols_with_mass}
        cn = {j: 0.0 for j in cols_with_mass}
        for (i, j), p in P.items():
            cp[j] += p * r[i]
        for (i, j), n in N.items():
            cn[j] += n / r[i]
        for j in cols_with_mass:
            s[j] = _mult(v.get(j, 0.0), cp[j], cn[j], "col", j)
        # row sweep: p~_i = Σ_j p_ij s_j ; n~_i = Σ_j n_ij / s_j
        rp = {i: 0.0 for i in rows_with_mass}
        rn = {i: 0.0 for i in rows_with_mass}
        for (i, j), p in P.items():
            rp[i] += p * s[j]
        for (i, j), n in N.items():
            rn[i] += n / s[j]
        for i in rows_with_mass:
            r[i] = _mult(u.get(i, 0.0), rp[i], rn[i], "row", i)
        it += 1
        res = residual()

    cells: Dict[Cell, float] = {}
    for (i, j), p in P.items():
        cells[(i, j)] = r[i] * p * s[j]
    for (i, j), n in N.items():
        cells[(i, j)] = cells.get((i, j), 0.0) - n / (r[i] * s[j])

    return BalanceResult(cells=cells, locked=locked, iterations=it,
                         converged=res <= tol, max_residual=res, r=r, s=s)


def uncertainty_bands(prior: Dict[Cell, float],
                      row_totals: Dict[Hashable, float],
                      col_totals: Dict[Hashable, float],
                      locked: Dict[Cell, float] | None = None,
                      k: int = 30, noise: float = 0.01,
                      seed: int = 0, **solve_kw) -> Dict[Cell, tuple]:
    """Per-cell (p5, p50, p95) bands via margin-perturbation resampling.

    Free margins get multiplicative jitter ~ U(1-noise, 1+noise); each sample
    is rebalanced (jittered columns rescaled so grand totals still agree —
    the accounting identity is never broken, even in resampling). Locked
    cells return zero-width bands: observed is observed.
    """
    locked = dict(locked or {})
    rng = random.Random(seed)
    samples: Dict[Cell, list] = {}
    for _ in range(k):
        ju = {i: t * rng.uniform(1.0 - noise, 1.0 + noise)
              for i, t in row_totals.items()}
        jv = {j: t * rng.uniform(1.0 - noise, 1.0 + noise)
              for j, t in col_totals.items()}
        # restore the accounting identity: rescale columns to the jittered
        # row grand total (keeps every sample a valid balancing problem)
        sju, sjv = sum(ju.values()), sum(jv.values())
        if sjv != 0.0:
            jv = {j: t * (sju / sjv) for j, t in jv.items()}
        res = solve_gras(prior, ju, jv, locked, **solve_kw)
        for cell, val in res.cells.items():
            samples.setdefault(cell, []).append(val)
    bands: Dict[Cell, tuple] = {}
    for cell, vals in samples.items():
        vals.sort()
        n = len(vals)
        bands[cell] = (vals[max(0, int(0.05 * n) - 0)],
                       vals[n // 2],
                       vals[min(n - 1, int(0.95 * n))])
    for cell, val in locked.items():
        bands[cell] = (val, val, val)
    return bands
