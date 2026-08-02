"""State-revenue dependence — how much of a firm's RECENT business is the state.

DERIVED, register-faithful, TEMPORALLY ALIGNED. For each firm we take the years it
has a mapped net-turnover figure (the latest few závierky), then:
  * recent_revenue = Σ net turnover over those years,
  * recent_state   = Σ trusted state->supplier contracts SIGNED in those same years
                     (role via ESA2010 S.13, amounts filtered to crz_amount_flag.flag='ok'),
  * dep_recent     = recent_state / recent_revenue  (HEADLINE) — an ORDINAL
                     state-contract INTENSITY (commitments / turnover), NOT a
                     literal payment share: contract != payment, so a true share
                     needs the faktúry/objednávky layer.
Aligning the periods is deliberate: it stops a firm's 2017 contract peak being
divided by its 2024 near-zero turnover (the GUARANT->Bellafino case, 2026-07-13),
so the ranking measures CURRENT dependence, not a stale ratio.

Buckets:
  * 'ranked'      — recent_revenue >= revenue_floor: the interpretable list.
  * 'flag'        — recent_revenue < floor AND lifetime_state >= flag_min: REVIEW
                    (live shell / dormant-with-history / ER artifact / amount error),
                    a data pattern to examine. Row carries recent_state + lifetime_state so a
                    human can tell live from dormant.
  * 'below_floor' — small firm, unremarkable lifetime.
Only firms that are BOTH a state supplier AND have a mapped turnover get a row.
"""
from __future__ import annotations


def compute_dependence(conn, revenue_floor: float = 1e6,
                       flag_min: float = 1e6) -> dict:
    """(Re)build entity_state_dependence. Set-based, idempotent. Returns bucket counts."""
    conn.execute("DELETE FROM entity_state_dependence")
    conn.execute(f"""
        INSERT INTO entity_state_dependence
          (entity_id, canonical_name, rev_years, recent_revenue, recent_state,
           lifetime_state, dep_recent, bucket, derived_at, provenance)
        WITH party AS (
          SELECT c.crz_id, c.amount_total, year(c.date_signed) AS yr,
                 e1.entity_id ent1, r1.esa2010_code esa1,
                 e2.entity_id ent2, r2.esa2010_code esa2
          FROM crz_contract c
          JOIN crz_amount_flag f ON f.crz_id = c.crz_id AND f.flag = 'ok'
          LEFT JOIN er_edge e1 ON e1.source_id = c.crz_id AND e1.source_table = 'crz_party1'
          LEFT JOIN er_edge e2 ON e2.source_id = c.crz_id AND e2.source_table = 'crz_party2'
          LEFT JOIN rpo_entity r1 ON r1.rpo_id = e1.entity_id
          LEFT JOIN rpo_entity r2 ON r2.rpo_id = e2.entity_id
        ),
        flow AS (
          SELECT amount_total, yr,
            CASE WHEN COALESCE(esa1 LIKE '13%', FALSE) THEN ent2 ELSE ent1 END AS supplier_id
          FROM party
          WHERE COALESCE(esa1 LIKE '13%', FALSE) <> COALESCE(esa2 LIKE '13%', FALSE)
        ),
        c_total AS (SELECT supplier_id, SUM(amount_total) tot
                    FROM flow WHERE supplier_id IS NOT NULL GROUP BY 1),
        c_year AS (SELECT supplier_id, yr, SUM(amount_total) v
                   FROM flow WHERE supplier_id IS NOT NULL GROUP BY 1, 2),
        ruz_link AS (SELECT entity_id, source_id ruz_unit_id
                     FROM er_edge WHERE source_table = 'ruz_unit'),
        rev_year AS (
          SELECT entity_id, ry, revenue FROM (
            SELECT l.entity_id, CAST(substr(s.period_to, 1, 4) AS INT) ry,
                   v.value_num revenue,
                   ROW_NUMBER() OVER (PARTITION BY l.entity_id,
                     CAST(substr(s.period_to, 1, 4) AS INT) ORDER BY s.period_to DESC) rn
            FROM ruz_link l
            JOIN ruz_statement s ON s.ruz_unit_id = l.ruz_unit_id
            JOIN ruz_report rep ON rep.ruz_statement_id = s.ruz_statement_id
            JOIN ruz_revenue_map m ON m.template_id = rep.template_id
            JOIN ruz_report_value v ON v.ruz_report_id = rep.ruz_report_id
                 AND v.table_idx = m.income_table_idx AND v.position = m.revenue_position
            WHERE v.value_num > 0
          ) WHERE rn = 1
        ),
        rev_agg AS (SELECT entity_id, COUNT(*) n_years, SUM(revenue) recent_revenue
                    FROM rev_year GROUP BY 1),
        recent_state AS (
          SELECT ry.entity_id, SUM(cy.v) rs
          FROM rev_year ry JOIN c_year cy ON cy.supplier_id = ry.entity_id AND cy.yr = ry.ry
          GROUP BY 1
        )
        SELECT ra.entity_id, en.canonical_name, ra.n_years, ra.recent_revenue,
               COALESCE(rs.rs, 0), ct.tot,
               COALESCE(rs.rs, 0) / ra.recent_revenue AS dep_recent,
               CASE WHEN ra.recent_revenue >= {revenue_floor} THEN 'ranked'
                    WHEN ct.tot >= {flag_min} THEN 'flag'
                    ELSE 'below_floor' END AS bucket,
               now(), 'derived'
        FROM rev_agg ra
        JOIN er_entity en ON en.entity_id = ra.entity_id
        JOIN c_total ct ON ct.supplier_id = ra.entity_id
        LEFT JOIN recent_state rs ON rs.entity_id = ra.entity_id
    """)
    rows = conn.execute(
        "SELECT bucket, COUNT(*) FROM entity_state_dependence GROUP BY 1").fetchall()
    return {b: n for b, n in rows}
