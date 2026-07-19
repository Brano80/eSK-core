"""Entity resolution v0 — canonical entities over RPO/registeruz/CRZ staging.

v0 is deliberately deterministic and IČO-driven:
  * Canonical entity == RPO record (entity_id = rpo_id). RPO is the anchor
    because it unifies 70+ registers and its id survives IČO collisions.
  * IČO normalization: Slovak IČO is 8 digits; sources drop leading zeros
    inconsistently -> numeric values are zero-padded to 8 before comparison.
  * Disambiguation when one IČO -> several RPO records (real case: SLSP bank
    + two terminated branches):
        1 candidate                    -> 'ico_exact'       conf 0.98
        >1, exactly one alive          -> 'ico_multi_alive' conf 0.90
        >1, name-equal in pool         -> 'ico_multi_name'  conf 0.85
        otherwise                      -> er_unresolved 'ico_ambiguous'
    (pool = alive candidates if any are alive, else all candidates)
    Confidence is NEVER 1.0 — identity is an inference, not an observation.
  * Name-only matching (parties without IČO) is v1 work; v0 records them in
    er_unresolved('no_ico') so the unmatched mass is measurable from day one.

Implementation is SET-BASED SQL inside DuckDB (hard-won: bulk
paths, not row loops — crz has millions of parties). Python-side norm_ico /
norm_name mirror the SQL expressions and exist for scripts and tests.
"""
from __future__ import annotations

import unicodedata
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def norm_ico(raw: str | None) -> str | None:
    """Zero-pad numeric IČO to 8 digits; pass non-numeric through stripped."""
    if raw is None:
        return None
    s = raw.strip().replace(" ", "")
    if not s:
        return None
    return s.zfill(8) if s.isdigit() and len(s) <= 8 else s


def norm_name(raw: str | None) -> str | None:
    """Lowercase, deaccent, collapse whitespace, strip trailing punctuation."""
    if raw is None:
        return None
    s = unicodedata.normalize("NFKD", raw)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = " ".join(s.lower().split())
    return s.rstrip(" .,") or None


# SQL twins of the normalizers (DuckDB built-ins)
_SQL_ICO = ("CASE WHEN x = '' THEN NULL "
            "WHEN regexp_matches(x, '^[0-9]{1,8}$') THEN lpad(x, 8, '0') "
            "ELSE x END")
_SQL_NAME = ("nullif(rtrim(trim(regexp_replace(strip_accents(lower({c})), "
             "'\\s+', ' ', 'g')), ' .,'), '')")


def init_schema(conn, schema_sql_path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def build_entities_from_rpo(conn) -> int:
    """One canonical entity per RPO record. Rebuildable, set-based."""
    conn.execute("DELETE FROM er_entity")
    conn.execute(f"""
        INSERT INTO er_entity
        SELECT e.rpo_id,
               (SELECT n.name FROM rpo_entity_name n
                WHERE n.rpo_id = e.rpo_id AND n.valid_to IS NULL
                ORDER BY n.valid_from DESC LIMIT 1),
               (SELECT {_SQL_ICO} FROM
                  (SELECT trim(replace(coalesce(e.ico, ''), ' ', '')) AS x)),
               e.termination, e.source_register_code, now()
        FROM rpo_entity e""")
    n, = conn.execute("SELECT COUNT(*) FROM er_entity").fetchone()
    return n


def _resolve_source(conn, source_table: str, source_sql: str) -> None:
    """Set-based resolution of one source. `source_sql` must yield columns
    (source_id, ico_raw, name_raw). Writes er_edge + er_unresolved."""
    conn.execute("DELETE FROM er_edge WHERE source_table = ?", [source_table])
    conn.execute("DELETE FROM er_unresolved WHERE source_table = ?",
                 [source_table])
    name_src = _SQL_NAME.format(c="s.name_raw")
    name_ent = _SQL_NAME.format(c="e.canonical_name")
    conn.execute(f"""
    CREATE OR REPLACE TEMP TABLE _decide AS
    WITH src AS ({source_sql}),
    norm AS (
      SELECT source_id, name_raw,
             (SELECT {_SQL_ICO} FROM
                (SELECT trim(replace(coalesce(ico_raw, ''), ' ', '')) AS x))
             AS ico_norm
      FROM src),
    cand AS (
      SELECT s.source_id, s.name_raw, s.ico_norm,
             e.entity_id, e.terminated,
             ({name_ent} = {name_src}) AS name_eq
      FROM norm s JOIN er_entity e ON e.ico_norm = s.ico_norm),
    agg AS (
      SELECT source_id, name_raw, ico_norm,
             COUNT(*) AS n_cand,
             COUNT(*) FILTER (terminated IS NULL) AS n_alive,
             max(CASE WHEN n_cand_w = 1 THEN entity_id END) AS exact_id,
             max(CASE WHEN terminated IS NULL AND n_alive_w = 1
                      THEN entity_id END) AS alive_id,
             COUNT(*) FILTER (name_eq AND in_pool) AS n_name_eq,
             max(CASE WHEN name_eq AND in_pool THEN entity_id END) AS name_id
      FROM (SELECT *,
                   COUNT(*) OVER (PARTITION BY source_id) AS n_cand_w,
                   COUNT(*) FILTER (terminated IS NULL)
                       OVER (PARTITION BY source_id) AS n_alive_w,
                   (CASE WHEN COUNT(*) FILTER (terminated IS NULL)
                              OVER (PARTITION BY source_id) > 0
                         THEN terminated IS NULL ELSE TRUE END) AS in_pool
            FROM cand)
      GROUP BY source_id, name_raw, ico_norm),
    nomatch AS (
      SELECT n.* FROM norm n
      WHERE n.ico_norm IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM er_entity e
                        WHERE e.ico_norm = n.ico_norm)),
    noico AS (SELECT * FROM norm WHERE ico_norm IS NULL)
    SELECT * FROM agg
    UNION ALL BY NAME
    SELECT source_id, name_raw, ico_norm, 0 AS n_cand, 0 AS n_alive,
           NULL AS exact_id, NULL AS alive_id, 0 AS n_name_eq, NULL AS name_id
    FROM nomatch
    UNION ALL BY NAME
    SELECT source_id, name_raw, NULL AS ico_norm, -1 AS n_cand, 0 AS n_alive,
           NULL AS exact_id, NULL AS alive_id, 0 AS n_name_eq, NULL AS name_id
    FROM noico
    """)
    now = _now()
    conn.execute(f"""
        INSERT INTO er_edge
        SELECT CASE WHEN n_cand = 1 THEN exact_id
                    WHEN n_alive = 1 THEN alive_id
                    ELSE name_id END,
               ?, source_id,
               CASE WHEN n_cand = 1 THEN 'ico_exact'
                    WHEN n_alive = 1 THEN 'ico_multi_alive'
                    ELSE 'ico_multi_name' END,
               CASE WHEN n_cand = 1 THEN 0.98
                    WHEN n_alive = 1 THEN 0.90
                    ELSE 0.85 END,
               n_cand || ' candidate(s) for ico ' || ico_norm ||
                 ', ' || n_alive || ' alive',
               ?
        FROM _decide
        WHERE n_cand = 1
           OR (n_cand > 1 AND n_alive = 1)
           OR (n_cand > 1 AND n_alive <> 1 AND n_name_eq = 1)""",
        [source_table, now])
    conn.execute("""
        INSERT INTO er_unresolved
        SELECT ?, source_id, ico_norm,
               CASE WHEN n_cand = -1 THEN 'no_ico'
                    WHEN n_cand = 0 THEN 'ico_no_candidate'
                    ELSE 'ico_ambiguous' END,
               'name=' || coalesce(name_raw, '?') ||
                 CASE WHEN n_cand > 1 THEN ' (' || n_cand || ' candidates, '
                      || n_alive || ' alive, no name tiebreak)' ELSE '' END,
               ?
        FROM _decide
        WHERE n_cand IN (-1, 0)
           OR (n_cand > 1 AND n_alive <> 1 AND n_name_eq <> 1)""",
        [source_table, now])
    conn.execute("DROP TABLE _decide")


def backfill_canonical_names(conn) -> int:
    """Fill NULL er_entity.canonical_name from the MODAL CRZ contract party name.

    Some entities resolve on the rpo_id anchor but have no rpo_entity_name row, so
    build_entities_from_rpo leaves canonical_name NULL (e.g. ALPINE SLOVAKIA, KIA
    Bratislava — big state contractors). Their name is observed on their CRZ
    contracts, so take the most frequent party name for each entity's resolved
    contracts. Register-faithful (observed in CRZ), set-based, idempotent. Must run
    AFTER resolve_crz_parties (needs er_edge). Returns the number of rows filled."""
    conn.execute("DROP TABLE IF EXISTS _bn")
    conn.execute("""
      CREATE TEMP TABLE _bn AS
      WITH cand AS (
        SELECT ed.entity_id,
               CASE WHEN ed.source_table = 'crz_party1' THEN c.party1_name
                    ELSE c.party2_name END AS nm, COUNT(*) n
        FROM er_edge ed JOIN crz_contract c ON c.crz_id = ed.source_id
        WHERE ed.source_table IN ('crz_party1', 'crz_party2')
        GROUP BY 1, 2)
      SELECT entity_id, nm FROM (
        SELECT entity_id, nm,
               ROW_NUMBER() OVER (PARTITION BY entity_id ORDER BY n DESC, nm) rn
        FROM cand WHERE nm IS NOT NULL AND nm <> '')
      WHERE rn = 1""")
    n, = conn.execute("SELECT COUNT(*) FROM er_entity e JOIN _bn b "
                      "ON b.entity_id = e.entity_id WHERE e.canonical_name IS NULL"
                      ).fetchone()
    conn.execute("""
      UPDATE er_entity SET canonical_name =
        (SELECT nm FROM _bn WHERE _bn.entity_id = er_entity.entity_id)
      WHERE canonical_name IS NULL AND entity_id IN (SELECT entity_id FROM _bn)""")
    conn.execute("DROP TABLE _bn")
    return n


def resolve_ruz_units(conn) -> None:
    _resolve_source(conn, "ruz_unit",
                    "SELECT ruz_unit_id AS source_id, ico AS ico_raw, "
                    "name AS name_raw FROM ruz_unit")


def resolve_crz_parties(conn) -> None:
    for side in ("1", "2"):
        _resolve_source(conn, f"crz_party{side}",
                        f"SELECT crz_id AS source_id, party{side}_ico AS "
                        f"ico_raw, party{side}_name AS name_raw "
                        f"FROM crz_contract")
    # entities with no rpo_entity_name now get a name from their CRZ contracts
    backfill_canonical_names(conn)


def resolution_stats(conn) -> dict:
    """Coverage report — the number the twin must always be able to state."""
    stats = {}
    for st in ("ruz_unit", "crz_party1", "crz_party2"):
        ok, = conn.execute("SELECT COUNT(*) FROM er_edge "
                           "WHERE source_table = ?", [st]).fetchone()
        bad, = conn.execute("SELECT COUNT(*) FROM er_unresolved "
                            "WHERE source_table = ?", [st]).fetchone()
        stats[st] = {"resolved": ok, "unresolved": bad,
                     "coverage": ok / (ok + bad) if ok + bad else None}
    return stats
