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
