"""Amount data-quality gate — flags implausible CRZ contract amounts.

DERIVED and register-faithful: never mutates `crz_contract`; (re)builds the
`crz_amount_flag` table. An outlier is a DATA flag for human review, NEVER a
finding or a statement about the contract or its parties (project rule: surface
risk, never assert conclusions). Value-weighted queries filter `flag = 'ok'`.

Why this exists: a handful of garbage `amount_total` values dominate any
SUM(amount_total). Measured 2026-07-13 on the full CRZ load — 3 contracts > EUR
10 bn sum to EUR 328 bn (~47% of the entire "value-bearing" total); the largest,
a village -> gardeners'-union "contract" of EUR 230 bn, is nonsense. Every
value-weighted metric is meaningless until these are gated.

Thresholds (sourced, data-calibrated 2026-07-13):
  * SK nominal GDP ~EUR 130 bn (2024); state budget ~EUR 30 bn/yr.
  * Largest REAL single public contract observed ~EUR 4.6 bn (SR<->EU funds
    framework; both amount fields agree). Typical real megaprojects EUR 1-2 bn
    (e.g. the D4/R7 PPP ~1.9 bn). No single SK contract is physically > EUR 10 bn.
  => amount_total > EUR 10 bn            -> 'implausible' (exclude from value sums)
     EUR 1-10 bn                         -> 'review'      (rare real megaprojects
                                                           mixed with errors)
     total > 100x the contract field     -> 'review'      (typo in one field)
     else                                -> 'ok'
Measured tier counts (2026-07-13): ok ~3.27M, review ~10, implausible 3.
"""
from __future__ import annotations

# Sourced thresholds — see module docstring. EUR.
IMPLAUSIBLE_ABS = 1e10   # 10 bn — above any physically possible single SK contract
REVIEW_ABS = 1e9         # 1 bn  — gray zone: real megaprojects mixed with errors
DIVERGENCE_X = 100       # amount_total vs amount_contract typo signal


def flag_amounts(conn) -> int:
    """(Re)build crz_amount_flag over every value-bearing contract. Set-based,
    idempotent. Returns the number of rows flagged."""
    conn.execute("DELETE FROM crz_amount_flag")
    conn.execute(f"""
        INSERT INTO crz_amount_flag
        (crz_id, amount_total, flag, reason, derived_at, provenance)
        SELECT crz_id, amount_total,
          CASE
            WHEN amount_total > {IMPLAUSIBLE_ABS} THEN 'implausible'
            WHEN amount_total > {REVIEW_ABS}      THEN 'review'
            WHEN amount_contract > 0
                 AND amount_total > {DIVERGENCE_X} * amount_contract THEN 'review'
            ELSE 'ok'
          END,
          CASE
            WHEN amount_total > {IMPLAUSIBLE_ABS} THEN 'exceeds_single_contract_ceiling'
            WHEN amount_total > {REVIEW_ABS}      THEN 'gray_zone_megaproject'
            WHEN amount_contract > 0
                 AND amount_total > {DIVERGENCE_X} * amount_contract THEN 'field_divergence'
            ELSE 'within_bounds'
          END,
          now(), 'derived'
        FROM crz_contract
        WHERE amount_total IS NOT NULL AND amount_total > 0
    """)
    n, = conn.execute("SELECT COUNT(*) FROM crz_amount_flag").fetchone()
    return n


def amount_flag_stats(conn) -> dict:
    """flag -> {contracts, value_eur} — the honesty number for data quality."""
    rows = conn.execute("""
        SELECT flag, COUNT(*), COALESCE(SUM(amount_total), 0)
        FROM crz_amount_flag GROUP BY flag ORDER BY 3 DESC""").fetchall()
    return {r[0]: {"contracts": r[1], "value_eur": r[2]} for r in rows}
