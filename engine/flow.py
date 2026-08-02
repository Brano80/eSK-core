"""M0 — the smallest gated money-flow. See docs/reconciliation-milestone.md.

Builds the from-whom-to-whom matrix of realised § 5b payments (payer body → payee
firm), attaches the two independent margins (budget outturn Eᵢ on the source side,
filed turnover Tⱼ on the sink side), and runs the gate: reconcile each margin,
label the residual, surface the violation, never silently adjust.

M0 estimates nothing. The gate here proves that every euro has a source and a
sink, and that neither margin is breached without it being flagged. The estimator
(M1) fills residuals later; this layer only tells the truth about what is observed.

Discipline carried from the rest of the engine: IČOs keyed only through
`sql_norm_ico`; every INSERT names its columns; a payment missing a payer or a
payee never enters a cell — it is counted in a visible excluded pile instead.
"""
from __future__ import annotations

from typing import Optional

from entity.resolve import sql_norm_ico

# a body's § 5b invoices are a lower bound on its outlay (below-threshold and
# non-invoice spending are not published), so observed ≤ control is EXPECTED and
# fine. Only observed EXCEEDING the control is a breach. The tolerance absorbs
# rounding and timing noise, not real overspend.
VIOLATION_TOL = 0.005

_PAYER = sql_norm_ico("f.objednavatel_ico")
_PUB = sql_norm_ico("f.dodavatel_ico")

# D-051: the reconciliation is annual, so a cell needs a year. THE payment date is
# datum_uhrady, but some feeds (Ministry of Defence) never publish one — they carry
# a receipt/accounting date instead. Fall back to the best available date so those
# rows can be placed in a budget year. The imprecision (receipt vs payment) is a
# documented caveat; budget execution is cash-basis, and the two rarely straddle a
# year boundary.
_PDATE = "COALESCE(f.datum_uhrady, f.datum_uctovania, f.datum_dorucenia)"


def _cell_source(conn) -> str:
    """FROM/SELECT that yields one row per invoice with its payer, payee and the
    provenance of the payee key. Folds in the name bridge where the published IČO
    is unusable, exactly as the payment tools do — but keeps the two apart."""
    has_link = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'faktura_supplier_link'").fetchone() is not None
    link = (
        "LEFT JOIN faktura_supplier_link l ON l.faktura_uid = f.faktura_uid "
        "AND l.dodavatel_ico IS NOT NULL" if has_link else "")
    bridged = "l.dodavatel_ico" if has_link else "NULL"
    payer_key = payer_key_sql()
    return f"""
        SELECT year({_PDATE})                             AS yr,
               {payer_key}                                AS payer_ico,
               COALESCE({_PUB}, {bridged})                AS payee_ico,
               CASE WHEN {_PUB} IS NOT NULL THEN 'observed'
                    WHEN {bridged} IS NOT NULL THEN 'name_match' END AS provenance,
               f.hodnota_eur                              AS eur
        FROM faktura f {link}
        WHERE NOT COALESCE(f.storno, FALSE)"""


def build_flow_cells(conn) -> dict:
    """(Re)build flow_cell from the invoice layer. Returns a delta + exclusions
    report — a builder that states its own effect, not its intentions (D-038)."""
    before = conn.execute("SELECT COUNT(*) FROM flow_cell").fetchone()[0]
    conn.execute("DELETE FROM flow_cell")
    conn.execute(f"""
        INSERT INTO flow_cell
          (period_year, payer_ico, payee_ico, payee_entity, eur, n_invoices,
           provenance, derived_at)
        WITH src AS ({_cell_source(conn)}),
        -- D-048: er_entity.ico_norm is NOT unique (one IČO → several entity rows),
        -- so the entity join must come AFTER aggregation. Joining first fanned each
        -- invoice into N rows and multiplied SUM(eur). One deterministic entity per
        -- IČO, attached to the finished cell.
        ico_entity AS (
          SELECT ico_norm, MAX(entity_id) AS entity_id
          FROM er_entity WHERE ico_norm IS NOT NULL GROUP BY ico_norm),
        agg AS (
          SELECT s.yr, s.payer_ico, s.payee_ico, s.provenance,
                 SUM(s.eur) AS eur, COUNT(*) AS n
          FROM src s
          WHERE s.yr IS NOT NULL AND s.payer_ico IS NOT NULL
            AND s.payee_ico IS NOT NULL AND s.eur IS NOT NULL
          GROUP BY s.yr, s.payer_ico, s.payee_ico, s.provenance)
        SELECT a.yr, a.payer_ico, a.payee_ico, ie.entity_id, a.eur, a.n,
               a.provenance, now()
        FROM agg a LEFT JOIN ico_entity ie ON ie.ico_norm = a.payee_ico""")
    after = conn.execute("SELECT COUNT(*) FROM flow_cell").fetchone()[0]

    # what could NOT enter a cell, and why — named, not dropped in silence
    exc = conn.execute(f"""
        WITH src AS ({_cell_source(conn)})
        SELECT
          COUNT(*) FILTER (WHERE payer_ico IS NULL)                       AS no_payer,
          COUNT(*) FILTER (WHERE payee_ico IS NULL)                       AS no_payee,
          COUNT(*) FILTER (WHERE yr IS NULL AND payer_ico IS NOT NULL
                             AND payee_ico IS NOT NULL)                   AS no_year,
          ROUND(SUM(eur) FILTER (WHERE yr IS NULL OR payer_ico IS NULL
                             OR payee_ico IS NULL) / 1e6, 1)              AS excl_eur_m
        FROM src""").fetchone()
    return {"cells_before": before, "cells_after": after,
            "excluded_no_payer": exc[0], "excluded_no_payee": exc[1],
            "excluded_no_year": exc[2], "excluded_eur_millions": exc[3]}


_NAMEN = ("nullif(rtrim(trim(regexp_replace(strip_accents(lower({c})),"
          "'\\s+', ' ', 'g')), ' .,'), '')")


def _chn(col: str) -> str:
    """Name key for chapter↔body matching. On top of the usual normalisation it
    collapses the one systematic difference between the two registers: the budget
    writes ministries as '… SR', the entity graph often as '… Slovenskej
    republiky'. Without this, real ministries (MŽP, MZVEZ…) fail to match their
    chapter purely on that abbreviation (seen on the first live run)."""
    return (f"regexp_replace({_NAMEN.format(c=col)}, "
            "'slovenskej republik[a-z]*', 'sr', 'g')")


def payer_key_sql() -> str:
    """The payer key for a faktura row `f`: its normalised buyer IČO, or — when the
    feed publishes no IČO, only a name (D-050) — a 'name:' + normalised buyer name
    key. The prefix keeps a name-key unmistakable from a real IČO."""
    return (f"COALESCE({_PAYER}, CASE WHEN f.objednavatel_nazov IS NOT NULL "
            f"THEN 'name:' || {_chn('f.objednavatel_nazov')} END)")


def load_org_tree(conn, org_rows: list[dict]) -> int:
    """Load rozpocet.sk's flattened org tree (org → chapter). Names are normalised
    the same way the payer side is, so the rollup match is like-for-like."""
    conn.execute("DELETE FROM flow_org")
    for r in org_rows:
        conn.execute("""INSERT INTO flow_org
            (org_name, name_norm, chapter_code, chapter_name)
            VALUES (?, NULL, ?, ?)""",
            [r.get("org_name"), r.get("chapter_code"), r.get("chapter_name")])
    conn.execute(f"UPDATE flow_org SET name_norm = {_chn('org_name')}")
    return len(org_rows)


def build_payer_chapter_map(conn) -> int:
    """Map each paying body — ministry OR subordinate org — to its budget chapter,
    via the org tree (D-049/D-050 rollup). A ministry's chapter name maps to many
    IČOs, but each ORG name (DataCentrum, Štátna pokladnica, the ministry itself)
    is distinctive, so matching the payer's own name against the tree is precise.
    A payer whose name matches orgs in two different chapters stays unmapped —
    visible, never guessed. Returns the number of payers mapped."""
    conn.execute("DELETE FROM flow_payer_chapter")
    payer = sql_norm_ico("f.objednavatel_ico")
    has_ent = conn.execute("SELECT 1 FROM information_schema.tables "
                           "WHERE table_name = 'er_entity'").fetchone() is not None
    ent_name = "e.canonical_name" if has_ent else "NULL"
    ent_join = ("LEFT JOIN er_entity e ON e.ico_norm = p.payer_ico"
                if has_ent else "")
    pk = payer_key_sql()
    has_raw = conn.execute("SELECT 1 FROM information_schema.tables "
                           "WHERE table_name = 'faktura_raw'").fetchone() is not None
    # tier 2 (D-052): when a payer's OWN name doesn't match a chapter, fall back to
    # its feed PUBLISHER. A ministry's whole feed (all its sub-units, whatever their
    # names) belongs to that ministry's chapter, so the publisher — which the org
    # tree does know — resolves the sub-units the tree lists under other spellings.
    # publisher names carry trailing date suffixes ('… (od 1.1.2025)') — strip any
    # parenthetical before matching, or the ministry name never lines up with the
    # tree. (Seen live: 'VDZ VS Financie (od 1.1.2025)'.)
    pub_clean = r"regexp_replace(MAX(rr.publisher), '\s*\([^)]*\)', '', 'g')"
    pub_cte = (f"""pub_names AS (
          SELECT {pk} AS payer_ico, {_chn(pub_clean)} AS pub
          FROM faktura f LEFT JOIN faktura_raw rr ON rr.url = f.source_url
          WHERE rr.publisher IS NOT NULL GROUP BY {pk}),"""
        if has_raw else "pub_names AS (SELECT NULL AS payer_ico, NULL AS pub),")
    conn.execute(f"""
        INSERT INTO flow_payer_chapter
          (payer_ico, chapter_code, chapter_name, matched_name, provenance,
           derived_at)
        WITH payers AS (
          SELECT DISTINCT payer_ico FROM flow_cell WHERE payer_ico IS NOT NULL),
        feed_names AS (
          SELECT {payer} AS payer_ico, MAX(f.objednavatel_nazov) AS nm
          FROM faktura f WHERE f.objednavatel_nazov IS NOT NULL GROUP BY 1),
        {pub_cte}
        pnames AS (
          -- a name-key ('name:…', D-050) already carries the normalised buyer name;
          -- an IČO payer is named by the entity graph or its own feed
          SELECT p.payer_ico,
                 CASE WHEN p.payer_ico LIKE 'name:%'
                      THEN substr(p.payer_ico, 6)
                      ELSE COALESCE(MAX({_chn(ent_name)}),
                                    MAX({_chn('fn.nm')})) END AS nn,
                 MAX(pub.pub) AS pub
          FROM payers p {ent_join}
          LEFT JOIN feed_names fn ON fn.payer_ico = p.payer_ico
          LEFT JOIN pub_names pub ON pub.payer_ico = p.payer_ico
          GROUP BY p.payer_ico),
        matched AS (
          -- LEFT JOIN: every payer is recorded, mapped or not. Two match routes:
          -- the payer's own name, then (fallback) its publisher's name.
          SELECT pn.payer_ico, pn.nn AS nm,
                 COUNT(DISTINCT od.chapter_code) AS n_dir,
                 MAX(od.chapter_code) AS dir_code, MAX(od.chapter_name) AS dir_name,
                 COUNT(DISTINCT op.chapter_code) AS n_pub,
                 MAX(op.chapter_code) AS pub_code, MAX(op.chapter_name) AS pub_name
          FROM pnames pn
          LEFT JOIN flow_org od ON od.name_norm = pn.nn
          LEFT JOIN flow_org op ON op.name_norm = pn.pub
          GROUP BY pn.payer_ico, pn.nn)
        SELECT payer_ico,
               CASE WHEN n_dir = 1 THEN dir_code
                    WHEN n_dir = 0 AND n_pub = 1 THEN pub_code END,
               CASE WHEN n_dir = 1 THEN dir_name
                    WHEN n_dir = 0 AND n_pub = 1 THEN pub_name END, nm,
               CASE WHEN n_dir = 1 THEN 'name+tree'
                    WHEN n_dir = 0 AND n_pub = 1 THEN 'publisher+tree'
                    WHEN n_dir > 1 OR (n_dir = 0 AND n_pub > 1) THEN 'ambiguous'
                    ELSE 'unmatched' END,
               now()
        FROM matched""")
    return conn.execute("SELECT COUNT(*) FROM flow_payer_chapter "
                        "WHERE chapter_code IS NOT NULL").fetchone()[0]


def load_row_margins(conn, year: int, chapter_rows: list[dict],
                     purchasable: Optional[dict] = None) -> int:
    """Load budget expenditure (Eᵢ) for a year from the connector's output.

    `purchasable` (M1) is {chapter_code: {goods_services, capital}} — the invoiced
    part of each chapter's spend, so the reconciliation can bound observed invoices
    by what is actually invoiceable instead of by total outlay."""
    purchasable = purchasable or {}
    conn.execute("DELETE FROM flow_margin_row WHERE period_year = ?", [year])
    for r in chapter_rows:
        code = str(r.get("chapter_code"))
        ekv = purchasable.get(code, {})
        conn.execute("""
            INSERT INTO flow_margin_row
              (period_year, chapter_code, payer_ico, chapter_name,
               total_expenditure, goods_services, capital, source, provenance,
               derived_at)
            VALUES (?, ?, NULL, ?, ?, ?, ?, 'rozpocet.sk', 'mirrored', now())""",
            [year, r.get("chapter_code"), r.get("chapter_name"),
             r.get("expenditure_actual"), ekv.get("goods_services"),
             ekv.get("capital")])
    return len(chapter_rows)


def build_col_margins(conn, year: int) -> int:
    """Populate Tⱼ from filed turnover for every payee that has cells this year.

    D-055: entity_state_dependence.recent_revenue is a MULTI-YEAR SUM of turnover
    over rev_years, so applying it whole as a one-year bound is a scale error — the
    bound would be ~rev_years× too high and the column check could never fire, while
    still claiming 'within filed turnover'. We use the AVERAGE annual turnover
    (recent_revenue / rev_years) instead: time-matched in scale, so a firm whose
    one-year state receipts exceed its typical annual revenue is actually flagged.
    Refining to the specific period-year's turnover from registeruz is still an
    M0.1 improvement; the average is the honest interim bound, and its basis says so."""
    conn.execute("DELETE FROM flow_margin_col WHERE period_year = ?", [year])
    has_dep = conn.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'entity_state_dependence'").fetchone() is not None
    if not has_dep:
        return 0
    conn.execute("""
        INSERT INTO flow_margin_col
          (period_year, payee_entity, payee_ico, turnover, source, provenance,
           derived_at)
        SELECT ?, c.payee_entity, MAX(c.payee_ico),
               MAX(d.recent_revenue) / NULLIF(MAX(d.rev_years), 0),
               'registeruz (avg annual)', 'observed', now()
        FROM flow_cell c JOIN entity_state_dependence d ON d.entity_id = c.payee_entity
        WHERE c.period_year = ? AND c.payee_entity IS NOT NULL
          AND d.recent_revenue IS NOT NULL AND d.rev_years > 0
        GROUP BY c.payee_entity""", [year, year])
    return conn.execute("SELECT COUNT(*) FROM flow_margin_col "
                        "WHERE period_year = ?", [year]).fetchone()[0]


def reconcile(conn, year: int) -> dict:
    """The gate. Build flow_reconciliation for both axes of `year`."""
    conn.execute("DELETE FROM flow_reconciliation WHERE period_year = ?", [year])

    # ROW: reconcile at CHAPTER level — a chapter's observed § 5b euros (summed
    # across the ministry AND its subordinate orgs, via flow_payer_chapter) against
    # its budget expenditure Eᵢ. This is the rollup that makes DataCentrum et al.
    # land on the MF line instead of vanishing.
    # M1: the bound is the INVOICED part of the budget (goods/services + capital),
    # not total expenditure — § 5b invoices can only reconcile against what is
    # actually invoiced. Payroll, transfers and interest are a separate named
    # category, never compared to invoices. Falls back to total when the EKV split
    # is absent (older loads), tagged so the basis is visible.
    conn.execute(f"""
        INSERT INTO flow_reconciliation
          (period_year, axis, key_ico, key_entity, key_label, observed,
           observed_derived, control, control_total, control_basis, residual,
           status, note, derived_at)
        WITH agg AS (
          SELECT c.period_year AS yr, pc.chapter_code AS ch, SUM(c.eur) AS obs,
                 SUM(c.eur) FILTER (WHERE c.provenance = 'name_match') AS obs_der
          FROM flow_cell c
          JOIN flow_payer_chapter pc ON pc.payer_ico = c.payer_ico
               AND pc.chapter_code IS NOT NULL
          WHERE c.period_year = ?
          GROUP BY c.period_year, pc.chapter_code),
        b AS (
          SELECT a.yr, a.ch, a.obs, a.obs_der, m.chapter_name,
                 m.total_expenditure AS tot,
                 NULLIF(COALESCE(m.goods_services,0)+COALESCE(m.capital,0),0) AS purch
          FROM agg a LEFT JOIN flow_margin_row m
               ON m.period_year = a.yr AND m.chapter_code = a.ch),
        d AS (
          -- choose the bound, and NAME why. D-054: goods/services + capital must be
          -- ≤ total; when rozpocet's own two endpoints disagree and the parts exceed
          -- the whole, fall back to the total (the reliable aggregate) and flag it —
          -- never present an impossible "€671M of €585M" as ok.
          SELECT *,
                 CASE WHEN purch IS NULL THEN tot
                      WHEN tot IS NOT NULL AND purch > tot * (1 + {VIOLATION_TOL})
                           THEN tot
                      ELSE purch END AS ctrl,
                 CASE WHEN purch IS NULL AND tot IS NULL THEN 'none'
                      WHEN purch IS NULL THEN 'total'
                      WHEN tot IS NOT NULL AND purch > tot * (1 + {VIOLATION_TOL})
                           THEN 'total_ekv_inconsistent'
                      ELSE 'purchasable' END AS basis
          FROM b)
        SELECT yr, 'row', ch, NULL, chapter_name, obs, obs_der, ctrl, tot, basis,
               ctrl - obs,
               CASE WHEN ctrl IS NULL THEN 'no_control'
                    WHEN obs > ctrl * (1 + {VIOLATION_TOL}) THEN 'VIOLATION'
                    ELSE 'ok' END,
               CASE WHEN ctrl IS NULL THEN 'chapter has no budget loaded'
                    WHEN basis = 'total_ekv_inconsistent'
                    THEN 'EKV split (630+700) exceeds total — rozpocet '
                         'self-inconsistency; bound falls back to total'
                    WHEN basis = 'purchasable'
                    THEN 'observed vs goods/services + capital; residual = '
                         'unobserved invoiced spend (payroll/transfers excluded)'
                    ELSE 'residual vs TOTAL outlay (no EKV split loaded)' END,
               now()
        FROM d""", [year])

    # ROW, unmapped: a payer with no chapter still gets a visible line, never a
    # silent drop. no_control, because we have nothing independent to check it by.
    conn.execute("""
        INSERT INTO flow_reconciliation
          (period_year, axis, key_ico, key_entity, key_label, observed,
           observed_derived, control, residual, status, note, derived_at)
        SELECT c.period_year, 'row', c.payer_ico, NULL, c.payer_ico, SUM(c.eur),
               SUM(c.eur) FILTER (WHERE c.provenance = 'name_match'),
               NULL, NULL, 'no_control',
               'payer maps to no budget chapter (sub-unit or unmatched)', now()
        FROM flow_cell c
        LEFT JOIN flow_payer_chapter pc ON pc.payer_ico = c.payer_ico
             AND pc.chapter_code IS NOT NULL
        WHERE c.period_year = ? AND pc.payer_ico IS NULL
        GROUP BY c.period_year, c.payer_ico""", [year])

    # COL: a firm's inbound state euros vs its filed turnover Tⱼ. Keyed on payee_ico
    # (always present) so unresolved suppliers get their own line instead of all
    # collapsing into one NULL-entity bucket (D-048's sibling risk).
    conn.execute(f"""
        INSERT INTO flow_reconciliation
          (period_year, axis, key_ico, key_entity, key_label, observed,
           observed_derived, control, residual, status, note, derived_at)
        SELECT c.period_year, 'col', c.payee_ico, MAX(c.payee_entity),
               COALESCE(MAX(e.canonical_name), c.payee_ico), SUM(c.eur),
               SUM(c.eur) FILTER (WHERE c.provenance = 'name_match'),
               MAX(t.turnover), MAX(t.turnover) - SUM(c.eur),
               CASE WHEN MAX(t.turnover) IS NULL THEN 'no_control'
                    WHEN SUM(c.eur) > MAX(t.turnover) * (1 + {VIOLATION_TOL})
                         THEN 'VIOLATION'
                    ELSE 'ok' END,
               CASE WHEN MAX(t.turnover) IS NULL THEN 'no filed turnover on record'
                    WHEN SUM(c.eur) > MAX(t.turnover) * (1 + {VIOLATION_TOL})
                    THEN 'annual state receipts exceed AVG annual turnover — review'
                    ELSE 'within avg annual turnover (D-055 bound; not the '
                         'period-year figure)' END,
               now()
        FROM flow_cell c
        LEFT JOIN flow_margin_col t
             ON t.period_year = c.period_year AND t.payee_entity = c.payee_entity
        LEFT JOIN er_entity e ON e.entity_id = c.payee_entity
        WHERE c.period_year = ?
        GROUP BY c.period_year, c.payee_ico""", [year])

    assert_source_sink(conn, year)
    g = conn.execute("""
        SELECT axis, status, COUNT(*), ROUND(SUM(observed) / 1e6, 1)
        FROM flow_reconciliation WHERE period_year = ?
        GROUP BY 1, 2 ORDER BY 1, 2""", [year]).fetchall()
    return {"lines": [{"axis": a, "status": s, "n": n, "observed_eur_m": e}
                      for a, s, n, e in g]}


# M2.0: ESA2010 institutional sector from the first two digits of esa2010_code.
_SECTOR = ("CASE substr(r.esa2010_code, 1, 2) "
           "WHEN '11' THEN 'S.11' WHEN '12' THEN 'S.12' WHEN '13' THEN 'S.13' "
           "WHEN '14' THEN 'S.14' WHEN '15' THEN 'S.15' ELSE 'unknown' END")


def build_sector_flows(conn, year: int) -> dict:
    """Collapse the observed matrix's payee axis onto ESA2010 sector: the state's
    § 5b spending by counterparty sector. A supplier with no sector (not in the RPO
    mirror yet) lands in 'unknown' — a named gap, never dropped. The sector totals
    plus unknown must equal the observed cell total (the collapse loses no euro),
    which assert_sector_sink enforces."""
    conn.execute("DELETE FROM flow_sector WHERE period_year = ?", [year])
    has_rpo = conn.execute("SELECT 1 FROM information_schema.tables "
                           "WHERE table_name = 'rpo_entity'").fetchone() is not None
    sector = _SECTOR if has_rpo else "'unknown'"
    rpo_join = ("LEFT JOIN rpo_entity r ON r.rpo_id = c.payee_entity"
                if has_rpo else "")
    conn.execute(f"""
        INSERT INTO flow_sector
          (period_year, chapter_code, sector, eur, eur_derived, n_cells, derived_at)
        SELECT c.period_year, COALESCE(pc.chapter_code, 'unmapped'), {sector},
               SUM(c.eur), SUM(c.eur) FILTER (WHERE c.provenance = 'name_match'),
               COUNT(*), now()
        FROM flow_cell c
        LEFT JOIN flow_payer_chapter pc ON pc.payer_ico = c.payer_ico
             AND pc.chapter_code IS NOT NULL
        {rpo_join}
        WHERE c.period_year = ?
        GROUP BY 1, 2, {sector}""", [year])
    assert_sector_sink(conn, year)
    rows = conn.execute("""SELECT sector, ROUND(SUM(eur)/1e6, 2), SUM(n_cells)
        FROM flow_sector WHERE period_year = ? GROUP BY 1 ORDER BY 2 DESC""",
        [year]).fetchall()
    return {"by_sector": [{"sector": s, "eur_m": e, "cells": n} for s, e, n in rows]}


def build_macro_reconciliation(conn, year: int,
                               macro_purchases: Optional[float]) -> dict:
    """M2.1: reconcile the observed §5b total for the year against the macro
    national-accounts figure for government purchases (P.2 + P.51g). observed ≤ macro
    is expected — we see a subset of all government purchases; the gap is the
    unobserved part. observed > macro is impossible and surfaced as a VIOLATION.
    macro None → no_control (the Eurostat series wasn't available), never a fill."""
    conn.execute("DELETE FROM flow_macro WHERE period_year = ?", [year])
    observed = conn.execute("SELECT COALESCE(SUM(eur), 0) FROM flow_cell "
                            "WHERE period_year = ?", [year]).fetchone()[0]
    if macro_purchases is None:
        status, resid, cov, note = ("no_control", None, None,
            "Eurostat gov purchases (P.2+P.51g) unavailable for this year")
    elif observed > macro_purchases * (1 + VIOLATION_TOL):
        status, resid, cov, note = ("VIOLATION", macro_purchases - observed,
            observed / macro_purchases if macro_purchases else None,
            "observed §5b exceeds macro government purchases — review")
    else:
        resid = macro_purchases - observed
        cov = observed / macro_purchases if macro_purchases else None
        status, note = "ok", ("observed is the § 5b-visible share of national-"
                              "accounts government purchases; residual is unobserved")
    conn.execute("""INSERT INTO flow_macro
        (period_year, macro_purchases, observed, residual, coverage, status, note,
         source, provenance, derived_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'eurostat gov_10a_main (P.2+P.51g)',
                'mirrored', now())""",
        [year, macro_purchases, observed, resid, cov, status, note])
    return {"observed": observed, "macro": macro_purchases,
            "coverage": cov, "status": status}


def assert_sector_sink(conn, year: int) -> None:
    """The collapse invariant: every observed euro is counted under exactly one
    sector (a real one or 'unknown'), so the sector total equals the cell total."""
    cells = conn.execute("SELECT COALESCE(SUM(eur), 0) FROM flow_cell "
                         "WHERE period_year = ?", [year]).fetchone()[0]
    sect = conn.execute("SELECT COALESCE(SUM(eur), 0) FROM flow_sector "
                        "WHERE period_year = ?", [year]).fetchone()[0]
    if round(cells, 2) != round(sect, 2):
        raise AssertionError(
            f"sector collapse lost euros for {year}: cells €{cells:,.2f} vs "
            f"sectors €{sect:,.2f}")


def assert_source_sink(conn, year: int) -> None:
    """The invariant the whole layer rests on: every euro is counted once as a
    source and once as a sink, so the row total, the column total and the raw cell
    total are the same number. A mismatch means the builder leaked — raise."""
    cells = conn.execute("SELECT COALESCE(SUM(eur), 0) FROM flow_cell "
                         "WHERE period_year = ?", [year]).fetchone()[0]
    rows = conn.execute("""SELECT COALESCE(SUM(observed), 0) FROM flow_reconciliation
        WHERE period_year = ? AND axis = 'row'""", [year]).fetchone()[0]
    cols = conn.execute("""SELECT COALESCE(SUM(observed), 0) FROM flow_reconciliation
        WHERE period_year = ? AND axis = 'col'""", [year]).fetchone()[0]
    if round(cells, 2) != round(rows, 2) or round(cells, 2) != round(cols, 2):
        raise AssertionError(
            f"source≠sink for {year}: cells €{cells:,.2f}, rows €{rows:,.2f}, "
            f"cols €{cols:,.2f} — the matrix leaked")
    # and no cell without a source or a sink slipped in
    orphan = conn.execute("""SELECT COUNT(*) FROM flow_cell
        WHERE period_year = ? AND (payer_ico IS NULL OR payee_ico IS NULL
              OR eur IS NULL)""", [year]).fetchone()[0]
    if orphan:
        raise AssertionError(f"{orphan} cell(s) without a source, sink or amount")


def build_m0(conn, year: int, chapter_rows: Optional[list[dict]] = None,
             org_rows: Optional[list[dict]] = None,
             purchasable: Optional[dict] = None,
             macro_purchases: Optional[float] = None) -> dict:
    """Assemble M0 for one year end to end. `chapter_rows` is the budget connector's
    per-chapter expenditure; `org_rows` is its flattened org tree (for the
    payer→chapter rollup); `purchasable` (M1) is the per-chapter goods/services +
    capital split. Without a budget the row identity ships as no_control; without the
    tree, only payers whose own name is a chapter name map; without the EKV split, the
    row bound falls back to total expenditure."""
    rep = {"cells": build_flow_cells(conn)}
    if org_rows:
        rep["orgs_loaded"] = load_org_tree(conn, org_rows)
    rep["payers_mapped"] = build_payer_chapter_map(conn)
    if chapter_rows:
        rep["row_margins"] = load_row_margins(conn, year, chapter_rows, purchasable)
    rep["col_margins"] = build_col_margins(conn, year)
    rep["gate"] = reconcile(conn, year)
    rep["sectors"] = build_sector_flows(conn, year)      # M2.0
    rep["macro"] = build_macro_reconciliation(conn, year, macro_purchases)  # M2.1
    return rep
