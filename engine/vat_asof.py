"""VAT as-of anotácia (refinement konektora A).

Časovo zarovnáva pozorované § 5b platby k dátumu, keď dodávateľov VAT status
nadobudol účinnosť: koľko štát zaplatil PO zrušení registrácie DPH (delete_date)
/ po zverejnení dôvodov na zrušenie (publish_date), koľko predtým, a koľko v roku
účinnosti (ambiguous — nehádame). NEUTRÁLNY, zdrojovaný fakt; engine nerobí závery.

Stavia z flow_cell (gated matica, ročná granularita) × fs_vat_status — neobchádza
bránu, len jemnejší časový pohľad na tie isté pozorované platby.
"""
from __future__ import annotations


def _latest_status_cte() -> str:
    # najnovší snapshot na (ico, status); eff_date podľa typu statusu
    return """
    latest AS (
        SELECT ico, status,
               CASE WHEN status = 'deleted'
                    THEN COALESCE(delete_date, publish_date)
                    ELSE publish_date END              AS eff_date,
               snapshot_date,
               ROW_NUMBER() OVER (PARTITION BY ico, status
                                  ORDER BY snapshot_date DESC) AS rn
        FROM fs_vat_status
    )"""


def build_vat_asof(conn) -> dict:
    """Prepočíta flow_vat_asof z flow_cell × fs_vat_status. Vracia zhrnutie."""
    conn.execute("DELETE FROM flow_vat_asof")
    conn.execute(f"""
        INSERT INTO flow_vat_asof
        WITH {_latest_status_cte()}
        SELECT
            c.payee_ico, l.status, l.eff_date,
            SUM(CASE WHEN l.eff_date IS NOT NULL
                     AND c.period_year > EXTRACT(year FROM l.eff_date)
                     THEN c.eur ELSE 0 END)                                   AS eur_after,
            SUM(CASE WHEN l.eff_date IS NOT NULL
                     AND c.period_year < EXTRACT(year FROM l.eff_date)
                     THEN c.eur ELSE 0 END)                                   AS eur_before,
            SUM(CASE WHEN l.eff_date IS NULL
                     OR c.period_year = EXTRACT(year FROM l.eff_date)
                     THEN c.eur ELSE 0 END)                                   AS eur_ambiguous,
            SUM(CASE WHEN l.eff_date IS NOT NULL
                     AND c.period_year > EXTRACT(year FROM l.eff_date)
                     THEN c.n_invoices ELSE 0 END)                            AS n_after,
            MAX(l.snapshot_date)                                             AS snapshot_date,
            now()                                                            AS derived_at
        FROM flow_cell c
        JOIN latest l ON l.ico = c.payee_ico AND l.rn = 1
        GROUP BY c.payee_ico, l.status, l.eff_date
    """)
    total = conn.execute("SELECT COUNT(*) FROM flow_vat_asof").fetchone()[0]
    # per-status — sčítať 'after' NAPRIEČ statusmi by dvojito počítalo dodávateľov
    # s oboma statusmi (publish_date <= delete_date), tak reportujeme po statusoch.
    by = conn.execute("""
        SELECT status,
               COUNT(*) FILTER (WHERE eur_after > 0)  AS suppliers_after,
               COALESCE(SUM(eur_after), 0)            AS eur_after,
               COALESCE(SUM(eur_before), 0)           AS eur_before,
               COALESCE(SUM(eur_ambiguous), 0)        AS eur_ambiguous
        FROM flow_vat_asof GROUP BY status ORDER BY eur_after DESC""").fetchall()
    return {"rows": total,
            "by_status": [{"status": s, "suppliers_after": n, "eur_after": a,
                           "eur_before": b, "eur_ambiguous": m} for s, n, a, b, m in by]}
