"""Resolve an invoice's supplier by NAME when the feed publishes no IČO.

Ministerstvo obrany publishes ~400k invoices with an empty `ICO` field but a
supplier name on every row. Without a bridge those rows are dead weight: the
payment layer aggregates on `dodavatel_ico`, so they would land in the database
and never reach an answer.

This is what `er_name_variant` was built for. That dictionary holds every distinct
spelling each real IČO appears under in CRZ — 2,137 for one agency alone — so it
maps names the way the registers actually write them, not the way we imagine they
do.

Same discipline as every other link in this engine: resolve when the evidence is
unambiguous, REFUSE otherwise, never assert at confidence 1.0. A name that maps to
two different IČOs yields no link rather than a coin flip.
"""
from __future__ import annotations

import unicodedata

CONF = {"name_exact": 0.85, "name_norm": 0.80,
        # Several IČOs carry this spelling, but only one is credible: the rivals
        # fail the check digit or the register has seen them once or twice. That is
        # evidence about the RIVALS, not a popularity contest between them, so it
        # earns a link — at a confidence of its own, never folded into name_exact.
        "name_rivals_ruled_out": 0.70,
        # The only candidate, but its check digit does not hold. 22 of 34,117 real
        # RPO entities also fail it, so this is not a rejection — it is a link that
        # says out loud that its identifier is suspect.
        "name_ico_unchecked": 0.55}

# A rival must clear both bars to be credible: the digits must check out, and the
# register must know that IČO by more than a stray mention. Measured on the live
# table, this rules out the typo-manglings ('35914839' seen once under ZSSK's name)
# while leaving two genuinely identical-named firms both standing.
CREDIBLE_MIN_MENTIONS = 3
CREDIBLE_MIN_TOTAL = 10


def norm_name(raw: str | None) -> str | None:
    """Same normalisation as entity.resolve.norm_name — deaccent, lowercase,
    collapse whitespace, strip trailing punctuation. Kept identical on purpose:
    a name must key the same way here as it does when the dictionary is built."""
    if raw is None:
        return None
    s = unicodedata.normalize("NFKD", str(raw))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = " ".join(s.lower().split())
    return s.rstrip(" .,") or None


def resolve_supplier(name: str | None, candidates: list[dict]) -> dict:
    """name: the supplier name as published.
    candidates: rows from er_name_variant matching that name, each
                {ico_norm, name_variant, n, is_canonical}

    Returns {ico, method, confidence, n_candidates, evidence}. `ico` is None when
    the name cannot be placed on exactly one entity."""
    base = {"ico": None, "confidence": None, "n_candidates": 0}
    nn = norm_name(name)
    if not nn:
        return {**base, "method": "none", "evidence": "no supplier name published"}

    icos = {c["ico_norm"] for c in candidates if c.get("ico_norm")}
    base["n_candidates"] = len(icos)

    if not icos:
        return {**base, "method": "none",
                "evidence": f"name {nn!r} appears under no known IČO"}
    if len(icos) > 1:
        # Genuinely ambiguous: the same spelling is used by several entities.
        # Picking the most frequent would be a guess dressed as a match.
        return {**base, "method": "none",
                "evidence": f"name maps to {len(icos)} different IČOs"}

    ico = next(iter(icos))
    exact = any(c.get("name_variant") == name for c in candidates)
    method = "name_exact" if exact else "name_norm"
    return {"ico": ico, "method": method, "confidence": CONF[method],
            "n_candidates": 1,
            "evidence": ("exact spelling found in the register"
                         if exact else "matched after normalisation")}


def sql_resolve_invoice_suppliers() -> str:
    """Set-based resolution for the whole faktura table. Only invoices whose IČO the
    normaliser cannot make sense of are touched — a usable published IČO always
    wins over a name."""
    from entity.resolve import sql_norm_ico
    from entity.ico_check import sql_ico_checksum_ok
    return ("""
      CREATE OR REPLACE TEMP TABLE _sup AS
      WITH need AS (
        SELECT faktura_uid, dodavatel_nazov,
               nullif(rtrim(trim(regexp_replace(strip_accents(lower(dodavatel_nazov)),
                                                '\\s+', ' ', 'g')), ' .,'), '') AS nn
        FROM faktura
        -- D-043: "no IČO" means the twin cannot make one, not merely an empty
        -- string. 4,610 invoices worth €121M publish '0', 'None' or a 10-digit
        -- sentinel; those are names in need of a bridge, not usable keys.
        WHERE {ICO} IS NULL
          AND dodavatel_nazov IS NOT NULL),
      tot AS (SELECT ico_norm, SUM(n) AS all_n FROM er_name_variant GROUP BY 1),
      cand AS (
        SELECT n.faktura_uid, n.dodavatel_nazov, v.ico_norm,
               SUM(v.n) AS mentions, MAX(t.all_n) AS all_n,
               COUNT(*) FILTER (WHERE v.name_variant = n.dodavatel_nazov) AS exact_hits
        FROM need n JOIN er_name_variant v ON v.name_norm = n.nn
        JOIN tot t ON t.ico_norm = v.ico_norm
        GROUP BY 1, 2, 3),
      cred AS (
        SELECT *, ({CHK}) AS chk,
               ({CHK}) AND mentions >= {MINM} AND all_n >= {MINT} AS credible
        FROM cand),
      agg AS (
        SELECT faktura_uid, dodavatel_nazov,
               COUNT(*) AS n_icos,
               COUNT(*) FILTER (WHERE credible) AS n_cred,
               max(ico_norm) AS only_ico, max(exact_hits) AS only_exact,
               bool_and(chk) AS only_chk,
               max(ico_norm) FILTER (WHERE credible) AS cred_ico,
               max(exact_hits) FILTER (WHERE credible) AS cred_exact
        FROM cred GROUP BY 1, 2)
      SELECT faktura_uid, dodavatel_nazov,
             CASE WHEN n_icos = 1 THEN only_ico
                  WHEN n_cred = 1 THEN cred_ico END AS ico,
             CASE WHEN n_icos = 1 AND NOT only_chk THEN 'name_ico_unchecked'
                  WHEN n_icos = 1 AND only_exact > 0 THEN 'name_exact'
                  WHEN n_icos = 1 THEN 'name_norm'
                  WHEN n_cred = 1 THEN 'name_rivals_ruled_out'
                  ELSE 'none' END AS method,
             -- CAST: an untyped decimal literal comes back as Decimal and would
             -- not compare equal to the Python constant it came from
             CAST(CASE WHEN n_icos = 1 AND NOT only_chk THEN {C_UNCHK}
                  WHEN n_icos = 1 AND only_exact > 0 THEN {C_EXACT}
                  WHEN n_icos = 1 THEN {C_NORM}
                  WHEN n_cred = 1 THEN {C_RULED} END AS DOUBLE) AS confidence,
             n_icos AS n_candidates,
             CASE WHEN n_icos = 1 THEN only_chk ELSE TRUE END AS ico_checksum_ok
      FROM agg"""
      .replace("{ICO}", sql_norm_ico("dodavatel_ico"))
      .replace("{CHK}", sql_ico_checksum_ok("ico_norm"))
      .replace("{MINM}", str(CREDIBLE_MIN_MENTIONS))
      .replace("{MINT}", str(CREDIBLE_MIN_TOTAL))
      .replace("{C_UNCHK}", str(CONF["name_ico_unchecked"]))
      .replace("{C_EXACT}", str(CONF["name_exact"]))
      .replace("{C_NORM}", str(CONF["name_norm"]))
      .replace("{C_RULED}", str(CONF["name_rivals_ruled_out"])))
