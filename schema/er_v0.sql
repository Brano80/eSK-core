-- eSK schema v0 — entity resolution layer (DERIVED, not observed).
--
-- Design decisions:
--   * Canonical entities are ANCHORED on RPO: entity_id == rpo_id. RPO is the
--     unified register (70+ sources) and its id survives IČO collisions
--     (verified: one IČO -> several RPO records).
--   * Resolution edges are INFERENCES. They do NOT use the observed/mirrored/
--     balance-estimated provenance enum — that vocabulary is for data values.
--     Edges carry method + confidence + evidence instead, and are never
--     asserted as facts (project rule: identity is inferred, never asserted — applied to
--     identity itself).
--   * Everything that fails to resolve is RECORDED (er_unresolved), because
--     unresolved mass is a coverage metric the twin must report, not hide.

CREATE TABLE IF NOT EXISTS er_entity (
    entity_id      BIGINT PRIMARY KEY,   -- == anchor rpo_id
    canonical_name VARCHAR,
    ico_norm       VARCHAR,              -- zero-padded 8-digit where numeric
    terminated     DATE,                 -- from RPO; disambiguation input
    source_register_code VARCHAR,
    derived_at     TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS er_edge (
    entity_id    BIGINT NOT NULL,
    source_table VARCHAR NOT NULL,       -- 'ruz_unit' | 'crz_party1' | 'crz_party2'
    source_id    BIGINT NOT NULL,        -- ruz_unit_id | crz_id
    method       VARCHAR NOT NULL,       -- 'ico_exact' | 'ico_multi_alive' | 'ico_multi_name'
    confidence   DOUBLE NOT NULL,        -- 0..1; NEVER 1.0 — identity is inferred
    evidence     VARCHAR,
    derived_at   TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS er_unresolved (
    source_table VARCHAR NOT NULL,
    source_id    BIGINT NOT NULL,
    key_tried    VARCHAR,
    reason       VARCHAR NOT NULL,       -- 'no_ico' | 'ico_no_candidate' | 'ico_ambiguous'
    evidence     VARCHAR,
    derived_at   TIMESTAMP NOT NULL
);

-- Name-variant dictionary: every distinct spelling a real IČO appears under, with
-- how often. Measured 2026-07-22: ÚPSVR shows up under 2,137 spellings, a regional
-- authority under 1,984. We already pick a modal canonical name and DISCARD the
-- rest; this keeps them.
--
-- Why it is an asset, not waste: the variant->IČO map is training data nobody else
-- in SK holds. It powers the no-IČO matcher (name-only parties, 2.3M mentions) and
-- is publishable open data that makes other SK data projects want our entity spine.
-- Placeholder keys are already excluded upstream by norm_ico (D-030), so no fake
-- entity can accrue variants here.
CREATE TABLE IF NOT EXISTS er_name_variant (
    ico_norm     VARCHAR NOT NULL,
    name_variant VARCHAR NOT NULL,      -- as observed, trimmed; original casing/accents kept
    name_norm    VARCHAR,               -- deaccented lowercase, the match key
    n            INTEGER NOT NULL,      -- mentions carrying this exact spelling
    is_canonical BOOLEAN NOT NULL DEFAULT FALSE,
    derived_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (ico_norm, name_variant)
);
