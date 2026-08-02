"""E0 — EU tok cez bránu (obdoba M0 + M2.0 pre EU-kanál).

Z eu_payment_doc (vlastník/prijímateľ → dodávateľ → suma) staví gated maticu
kto-komu: zdroj = odtok, doklady bez IČO/sumy do POMENOVANEJ exclusion pile,
nič sa nevymýšľa. Potom kolaps osi dodávateľa na ESA2010 sektor. Rovnaká
disciplína a sektorové mapovanie ako engine/flow.py. Beží na hlavnej DB.

Suma je HRUBÝ objem dokladov (nie čistý tok — doklady sa môžu prekrývať naprieč
projektmi, obsahujú interné doklady a DPH). Agregované cez celé obdobie.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from entity.resolve import sql_norm_ico          # jediný kanonický IČO normalizér (SQL)

# Rovnaká tolerancia ako §5b col os (engine/flow.py VIOLATION_TOL) — nech sa brána
# na EU strane správa identicky.
COL_TOL = 0.005

# D-066: zdrojové dátumy dokladov nesú nemožné roky (videný rozsah 1922..7202) —
# parsovali sa ako platné a špinili per-rok buckety aj VIOLATION flagy. Year-
# plausibility gate (v duchu amount gate): rok sa uzná len ak padne do okna.
# EU 2014-2020 program + margin na predfinancovanie a uzávierku; ľahko doladiteľné.
EU_YEAR_MIN, EU_YEAR_MAX = 2007, 2027

# ESA2010 sektor z prvých 2 číslic esa2010_code — bit-for-bit ako flow.py._SECTOR.
_SECTOR_CASE = (
    "CASE substr(MAX(esa2010_code), 1, 2) "
    "WHEN '11' THEN 'S.11' WHEN '12' THEN 'S.12' WHEN '13' THEN 'S.13' "
    "WHEN '14' THEN 'S.14' WHEN '15' THEN 'S.15' ELSE 'unknown' END")


def build_eu_flow_cells(conn) -> dict:
    """Matica kto-komu z eu_payment_doc + pomenovaná exclusion pile."""
    conn.execute("DELETE FROM eu_flow_cell")
    conn.execute("DELETE FROM eu_flow_excluded")
    # bunky: platiteľ + príjemca + suma všetky prítomné
    conn.execute("""
        INSERT INTO eu_flow_cell
          (payer_ico, payee_ico, payee_entity, eur, n_docs, provenance, derived_at)
        SELECT vlastnik_ico, dodavatel_ico, NULL,
               SUM(celkova_vyska), COUNT(*), 'observed', now()
        FROM eu_payment_doc
        WHERE vlastnik_ico IS NOT NULL AND dodavatel_ico IS NOT NULL
          AND celkova_vyska IS NOT NULL
        GROUP BY vlastnik_ico, dodavatel_ico""")
    # exclusion pile: každý neúplný doklad práve v jednej kategórii (priorita
    # suma → platiteľ → príjemca), aby Σbunky + Σexcl = Σ všetky sumy dokladov.
    conn.execute("""
        INSERT INTO eu_flow_excluded (reason, n_docs, eur, derived_at)
        SELECT reason, COUNT(*), SUM(celkova_vyska), now() FROM (
          SELECT CASE WHEN celkova_vyska IS NULL THEN 'no_amount'
                      WHEN vlastnik_ico IS NULL THEN 'no_payer'
                      WHEN dodavatel_ico IS NULL THEN 'no_payee' END AS reason,
                 celkova_vyska
          FROM eu_payment_doc
          WHERE celkova_vyska IS NULL OR vlastnik_ico IS NULL OR dodavatel_ico IS NULL
        ) t GROUP BY reason""")
    assert_eu_source_sink(conn)
    n_cells, eur = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(eur),0) FROM eu_flow_cell").fetchone()
    payers = conn.execute("SELECT COUNT(DISTINCT payer_ico) FROM eu_flow_cell").fetchone()[0]
    payees = conn.execute("SELECT COUNT(DISTINCT payee_ico) FROM eu_flow_cell").fetchone()[0]
    excl = conn.execute("SELECT reason, n_docs, COALESCE(eur,0) FROM eu_flow_excluded "
                        "ORDER BY 2 DESC").fetchall()
    return {"cells": n_cells, "eur": eur, "payers": payers, "payees": payees,
            "excluded": [{"reason": r, "n": n, "eur": e} for r, n, e in excl]}


def assert_eu_source_sink(conn) -> None:
    """Nič neuniklo: každé euro je buď v bunke (menovaný platiteľ + príjemca),
    alebo v pomenovanej exclusion pile. Σbunky + Σexcl = Σ sumy všetkých dokladov.
    A žiadna bunka bez platiteľa/príjemcu/sumy."""
    docs = conn.execute("SELECT COALESCE(SUM(celkova_vyska),0) FROM eu_payment_doc "
                        "WHERE celkova_vyska IS NOT NULL").fetchone()[0]
    cells = conn.execute("SELECT COALESCE(SUM(eur),0) FROM eu_flow_cell").fetchone()[0]
    excl = conn.execute("SELECT COALESCE(SUM(eur),0) FROM eu_flow_excluded "
                        "WHERE eur IS NOT NULL").fetchone()[0]
    if round(cells + excl, 2) != round(docs, 2):
        raise AssertionError(
            f"EU zdroj≠odtok: bunky €{cells:,.2f} + excl €{excl:,.2f} "
            f"≠ doklady €{docs:,.2f} — matica pretiekla")
    orphan = conn.execute("SELECT COUNT(*) FROM eu_flow_cell WHERE payer_ico IS NULL "
                          "OR payee_ico IS NULL OR eur IS NULL").fetchone()[0]
    if orphan:
        raise AssertionError(f"{orphan} EU bunka(y) bez platiteľa/príjemcu/sumy")


def build_eu_sector(conn) -> dict:
    """Kolaps osi dodávateľa na ESA2010 sektor. 'unknown' = dodávateľ nie v RPO.
    Sektor + unknown = cely (assert_eu_sector_sink)."""
    conn.execute("DELETE FROM eu_flow_sector")
    has_rpo = conn.execute("SELECT 1 FROM information_schema.tables "
                           "WHERE table_name = 'rpo_entity'").fetchone() is not None
    if has_rpo:
        conn.execute(f"""
            INSERT INTO eu_flow_sector (sector, eur, n_cells, derived_at)
            SELECT COALESCE(s.sector, 'unknown'), SUM(c.eur), COUNT(*), now()
            FROM eu_flow_cell c
            LEFT JOIN (
                SELECT {sql_norm_ico('ico')} AS ico_n, {_SECTOR_CASE} AS sector
                FROM rpo_entity WHERE ico IS NOT NULL
                GROUP BY {sql_norm_ico('ico')}
            ) s ON s.ico_n = c.payee_ico
            GROUP BY 1""")
    else:
        conn.execute("INSERT INTO eu_flow_sector "
                     "SELECT 'unknown', SUM(eur), COUNT(*), now() FROM eu_flow_cell")
    assert_eu_sector_sink(conn)
    rows = conn.execute("SELECT sector, ROUND(SUM(eur)/1e6,2), SUM(n_cells) "
                        "FROM eu_flow_sector GROUP BY 1 ORDER BY 2 DESC").fetchall()
    return {"by_sector": [{"sector": s, "eur_m": e, "cells": n} for s, e, n in rows]}


def assert_eu_sector_sink(conn) -> None:
    cells = conn.execute("SELECT COALESCE(SUM(eur),0) FROM eu_flow_cell").fetchone()[0]
    sect = conn.execute("SELECT COALESCE(SUM(eur),0) FROM eu_flow_sector").fetchone()[0]
    if round(cells, 2) != round(sect, 2):
        raise AssertionError(f"EU sektorový kolaps stratil eurá: bunky €{cells:,.2f} "
                             f"vs sektory €{sect:,.2f}")


def build_eu_col(conn) -> dict:
    """E-col — stĺpcová identita: ročné EU príjmy dodávateľa vs jeho vykázaný obrat.

    Per-rok (dátum úhrady, inak vyhotovenie — oba z detailu, D-064 — ale len ak rok
    padne do EU_YEAR_MIN..EU_YEAR_MAX, D-066 plausibility gate) oproti
    AVG-ročnému obratu (recent_revenue/rev_years z entity_state_dependence —
    rovnaký D-055 bound ako §5b col os). Mapovanie
    dodávateľ IČO → entity_id (== rpo_id) cez er_entity.ico_norm; obrat cez to
    entity. EU príjem je HRUBÝ objem dokladov (nie čistý tok), takže signál je
    ešte mäkší než §5b observed — note to pomenúva; VIOLATION = 'na kontrolu'.

    Doklady s dodávateľom+sumou ale bez HODNOVERNÉHO dátumu (žiaden rok v okne — buď
    bez dátumu, alebo oba dátumy mimo okna) → pomenovaná pile 'no_year' (nedajú sa
    priradiť roku), nič sa nezahodí ticho (assert_eu_col_coverage). Keď obrat/ER
    tabuľky chýbajú (čerstvá DB), degradácia je čistá: obrat NULL → status
    no_control, label = IČO — nikdy sa nič nevymyslí."""
    conn.execute("DELETE FROM eu_flow_col")
    conn.execute("DELETE FROM eu_flow_col_excluded")

    # Rok = prvý HODNOVERNÝ z (dátum úhrady, dátum vyhotovenia — oba z detailu,
    # D-064), ktorého rok padne do okna EU_YEAR_MIN..EU_YEAR_MAX; inak NULL → no_year.
    # D-066: zdrojové dátumy nesú nemožné roky (1922/7202) čo sa parsujú ako platné
    # a špinia rok-buckety aj VIOLATION flagy. Plausibility výber (nie holý COALESCE):
    # úhrada ak je v okne, inak vyhotovenie ak je v okne, inak NULL — rieši out-of-range
    # roky aj recovery, keď jeden dátum je zlý a druhý dobrý.
    plausible_year = (
        f"CASE WHEN EXTRACT(year FROM datum_uhrady) BETWEEN {EU_YEAR_MIN} AND {EU_YEAR_MAX} "
        f"THEN EXTRACT(year FROM datum_uhrady) "
        f"WHEN EXTRACT(year FROM datum_vyhotovenia) BETWEEN {EU_YEAR_MIN} AND {EU_YEAR_MAX} "
        f"THEN EXTRACT(year FROM datum_vyhotovenia) END")

    # no_year pile: dodávateľ+suma prítomné, ale ŽIADEN hodnoverný rok v okne (buď bez
    # dátumu, alebo oba dátumy mimo okna) — jediný riadok, ak >0.
    conn.execute(f"""
        INSERT INTO eu_flow_col_excluded (reason, n_docs, eur, derived_at)
        SELECT 'no_year', COUNT(*), SUM(celkova_vyska), now()
        FROM eu_payment_doc
        WHERE dodavatel_ico IS NOT NULL AND celkova_vyska IS NOT NULL
          AND ({plausible_year}) IS NULL
        HAVING COUNT(*) > 0""")

    has_dep = conn.execute("SELECT 1 FROM information_schema.tables "
                           "WHERE table_name = 'entity_state_dependence'").fetchone() is not None
    has_er = conn.execute("SELECT 1 FROM information_schema.tables "
                          "WHERE table_name = 'er_entity'").fetchone() is not None

    # Voliteľné CTE podľa dostupných tabuliek — obrat aj label sú LEFT-joiny, takže
    # ich absencia dá NULL (no_control / IČO label), nie chybu.
    turn_cte = ent_cte = turn_join = ent_join = ""
    turn_sel, ent_id_sel, label_sel = "NULL", "NULL", "g.ico_n"
    if has_er:
        ent_cte = ("ent AS (SELECT ico_norm AS ico_n, MAX(entity_id) AS entity_id, "
                   "MAX(canonical_name) AS nm FROM er_entity WHERE ico_norm IS NOT NULL "
                   "GROUP BY ico_norm),\n        ")
        ent_join = "LEFT JOIN ent ON ent.ico_n = g.ico_n"
        ent_id_sel, label_sel = "ent.entity_id", "COALESCE(ent.nm, g.ico_n)"
        if has_dep:
            turn_cte = ("tm AS (SELECT e.ico_norm AS ico_n, "
                        "MAX(d.recent_revenue) / NULLIF(MAX(d.rev_years), 0) AS turnover "
                        "FROM er_entity e JOIN entity_state_dependence d "
                        "ON d.entity_id = e.entity_id WHERE e.ico_norm IS NOT NULL "
                        "AND d.recent_revenue IS NOT NULL AND d.rev_years > 0 "
                        "GROUP BY e.ico_norm),\n        ")
            turn_join = "LEFT JOIN tm ON tm.ico_n = g.ico_n"
            turn_sel = "tm.turnover"

    conn.execute(f"""
        INSERT INTO eu_flow_col
          (period_year, payee_ico, payee_entity, payee_label, eu_receipts, n_docs,
           turnover, residual, status, note, derived_at)
        WITH {turn_cte}{ent_cte}g AS (
          SELECT CAST({plausible_year} AS INTEGER) AS yr,
                 {sql_norm_ico('dodavatel_ico')} AS ico_n,
                 SUM(celkova_vyska) AS receipts, COUNT(*) AS n_docs
          FROM eu_payment_doc
          WHERE dodavatel_ico IS NOT NULL AND celkova_vyska IS NOT NULL
            AND ({plausible_year}) IS NOT NULL
          GROUP BY 1, 2)
        SELECT g.yr, g.ico_n, {ent_id_sel}, {label_sel}, g.receipts, g.n_docs,
               {turn_sel}, {turn_sel} - g.receipts,
               CASE WHEN {turn_sel} IS NULL THEN 'no_control'
                    WHEN g.receipts > {turn_sel} * (1 + {COL_TOL}) THEN 'VIOLATION'
                    ELSE 'ok' END,
               CASE WHEN {turn_sel} IS NULL
                    THEN 'žiadny vykázaný obrat na zázname'
                    WHEN g.receipts > {turn_sel} * (1 + {COL_TOL})
                    THEN 'ročné EU príjmy (hrubý objem dokladov) prekračujú '
                         'AVG-ročný obrat — na kontrolu'
                    ELSE 'v rámci AVG-ročného obratu (D-055 bound, nie údaj roka); '
                         'EU príjem = hrubý objem dokladov' END,
               now()
        FROM g {turn_join} {ent_join}""")

    assert_eu_col_coverage(conn)
    st = dict((s, (n, e)) for s, n, e in conn.execute(
        "SELECT status, COUNT(*), COALESCE(SUM(eu_receipts),0) "
        "FROM eu_flow_col GROUP BY status").fetchall())
    yrs = conn.execute("SELECT MIN(period_year), MAX(period_year) "
                       "FROM eu_flow_col").fetchone()
    excl = conn.execute("SELECT reason, n_docs, COALESCE(eur,0) "
                        "FROM eu_flow_col_excluded").fetchall()
    return {"by_status": {s: {"n": n, "eur": e} for s, (n, e) in st.items()},
            "years": yrs,
            "excluded": [{"reason": r, "n": n, "eur": e} for r, n, e in excl]}


def assert_eu_col_coverage(conn) -> None:
    """Pomenovaná medzera drží: Σ eu_flow_col.eu_receipts + Σ no_year (bez dátumu)
    = Σ celkova_vyska VŠETKÝCH dokladov s dodávateľom+sumou. Nič sa nezahodí ticho."""
    universe = conn.execute(
        "SELECT COALESCE(SUM(celkova_vyska),0) FROM eu_payment_doc "
        "WHERE dodavatel_ico IS NOT NULL AND celkova_vyska IS NOT NULL").fetchone()[0]
    placed = conn.execute("SELECT COALESCE(SUM(eu_receipts),0) "
                          "FROM eu_flow_col").fetchone()[0]
    excl = conn.execute("SELECT COALESCE(SUM(eur),0) FROM eu_flow_col_excluded "
                        "WHERE eur IS NOT NULL").fetchone()[0]
    if round(placed + excl, 2) != round(universe, 2):
        raise AssertionError(
            f"EU col medzera: umiestnené €{placed:,.2f} + no_year €{excl:,.2f} "
            f"≠ dodávateľské doklady €{universe:,.2f} — niečo sa stratilo")


def build_e0(conn) -> dict:
    """Orchestrátor: matica (gated) + sektorový kolaps + stĺpcová identita."""
    conn.execute((Path(__file__).resolve().parents[1] / "schema" / "eu_flow_v0.sql")
                 .read_text(encoding="utf-8"))
    m = build_eu_flow_cells(conn)
    s = build_eu_sector(conn)
    c = build_eu_col(conn)
    return {"matrix": m, "sector": s, "col": c}
