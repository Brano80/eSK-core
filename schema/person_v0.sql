-- eSK schema v0 — person resolution (DERIVED, not observed).
--
-- The costliest false merges in the whole system live here (name+DOB in a small
-- country). So: identity is NEVER asserted — every person carries a confidence
-- and a method, and name-only records are flagged when DOB-bearing homonyms exist.
-- Identity is never asserted; maximum caution (project rule). DOB is the disambiguator.
-- v1 source: rpvs_kuv (beneficial owners). Later: RPVS VerejniFunkcionari,
-- 357/2004 asset declarations, party donors — all via person_edge.

CREATE TABLE IF NOT EXISTS person_entity (
    person_id      BIGINT PRIMARY KEY,
    canonical_name VARCHAR,
    surname_norm   VARCHAR,
    forename_norm  VARCHAR,
    dob            VARCHAR,     -- 'YYYY-MM-DD' or NULL
    n_records      INTEGER,     -- source records merged into this person
    confidence     DOUBLE,      -- 0.85 name+dob, 0.40 name-only. NEVER 1.0.
    method         VARCHAR,     -- 'name_dob' | 'name_only' | 'name_only_has_dob_homonym'
    derived_at     TIMESTAMP NOT NULL,
    provenance     VARCHAR NOT NULL DEFAULT 'derived'
        CHECK (provenance = 'derived')
);

CREATE TABLE IF NOT EXISTS person_edge (
    person_id    BIGINT NOT NULL,
    source_table VARCHAR NOT NULL,   -- 'rpvs_kuv' (later: rpvs_vf, majetkove_priznania, party_donor)
    source_id    BIGINT NOT NULL,
    method       VARCHAR NOT NULL,
    confidence   DOUBLE NOT NULL,    -- never 1.0
    derived_at   TIMESTAMP NOT NULL,
    provenance   VARCHAR NOT NULL DEFAULT 'derived'
);
