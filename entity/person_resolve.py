"""Person resolution v1 — canonical people across sources, by name + DOB.

DERIVED. Identity is INFERRED, never asserted (identity is never asserted — at maximum strength here, where false merges are costliest). DOB is the
disambiguator: (surname, forename, dob) with a DOB = high confidence (0.85, never
1.0); a record missing DOB becomes a SEPARATE name-only person (0.40) and is
flagged when DOB-bearing homonyms exist — we never silently merge a bare name
into a specific person. v1 source: rpvs_kuv. Extend via person_edge later
(VerejniFunkcionari, asset declarations, donors).
"""
from __future__ import annotations

NAME_DOB_CONF = 0.85
NAME_ONLY_CONF = 0.40


def resolve_persons(conn) -> dict:
    """(Re)build person_entity + person_edge from rpvs_kuv. Returns counts."""
    conn.execute("DELETE FROM person_edge")
    conn.execute("DELETE FROM person_entity")

    conn.execute("""
        CREATE OR REPLACE TEMP TABLE _p AS
        SELECT kuv_id AS src_id, 'rpvs_kuv' AS src_table,
               NULLIF(lower(trim(priezvisko)), '') AS sur,
               NULLIF(lower(trim(meno)), '')       AS fore,
               trim(meno)       AS orig_fore,
               trim(priezvisko) AS orig_sur,
               NULLIF(substr(COALESCE(datum_narodenia, ''), 1, 10), '') AS dob
        FROM rpvs_kuv
        WHERE priezvisko IS NOT NULL AND meno IS NOT NULL
    """)
    conn.execute("""
        CREATE OR REPLACE TEMP TABLE _keys AS
        WITH d AS (SELECT DISTINCT sur, fore, dob FROM _p WHERE sur IS NOT NULL AND fore IS NOT NULL)
        SELECT sur, fore, dob,
               ROW_NUMBER() OVER (ORDER BY sur, fore, dob NULLS LAST) AS person_id,
               MAX(CASE WHEN dob IS NOT NULL THEN 1 ELSE 0 END)
                   OVER (PARTITION BY sur, fore) AS name_has_dob
        FROM d
    """)

    conn.execute(f"""
        INSERT INTO person_entity
        (person_id, canonical_name, surname_norm, forename_norm, dob,
         n_records, confidence, method, derived_at, provenance)
        SELECT k.person_id,
               MAX(p.orig_fore) || ' ' || MAX(p.orig_sur) AS canonical_name,
               k.sur, k.fore, k.dob,
               COUNT(p.src_id) AS n_records,
               CASE WHEN k.dob IS NOT NULL THEN {NAME_DOB_CONF} ELSE {NAME_ONLY_CONF} END,
               CASE WHEN k.dob IS NOT NULL THEN 'name_dob'
                    WHEN k.name_has_dob = 1 THEN 'name_only_has_dob_homonym'
                    ELSE 'name_only' END,
               now(), 'derived'
        FROM _keys k
        JOIN _p p ON p.sur = k.sur AND p.fore = k.fore
                 AND (p.dob IS NOT DISTINCT FROM k.dob)
        GROUP BY k.person_id, k.sur, k.fore, k.dob, k.name_has_dob
    """)
    conn.execute(f"""
        INSERT INTO person_edge
        (person_id, source_table, source_id, method, confidence, derived_at,
         provenance)
        SELECT k.person_id, p.src_table, p.src_id,
               CASE WHEN k.dob IS NOT NULL THEN 'name_dob' ELSE 'name_only' END,
               CASE WHEN k.dob IS NOT NULL THEN {NAME_DOB_CONF} ELSE {NAME_ONLY_CONF} END,
               now(), 'derived'
        FROM _p p
        JOIN _keys k ON p.sur = k.sur AND p.fore = k.fore
                    AND (p.dob IS NOT DISTINCT FROM k.dob)
    """)

    rows = conn.execute("SELECT method, COUNT(*) FROM person_entity GROUP BY 1").fetchall()
    stats = {m: n for m, n in rows}
    stats["persons"] = conn.execute("SELECT COUNT(*) FROM person_entity").fetchone()[0]
    stats["edges"] = conn.execute("SELECT COUNT(*) FROM person_edge").fetchone()[0]
    return stats
