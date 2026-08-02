-- eSK schema v0 — amendment links mined from CRZ's own `ref` field.
--
-- What this is: a LINK table (child record -> parent contract), not a value
-- table. It deliberately does NOT compute amount_effective. Measured 2026-07-21
-- on 20,178 resolved pairs, the child's amount_total does not carry one
-- consistent meaning: on SYTIQ 2025-099-090 amendments behave as signed deltas
-- that close to the cent, while linked "Oznámenie" records carry amounts larger
-- than the whole parent contract. Asserting a formula before that is measured is
-- exactly defect D-013.
--
-- Coverage is partial BY CONSTRUCTION: `ref` is populated on ~1.2% of records,
-- and amendments attached to a contract's crz.gov.sk page without their own
-- record are not here at all and have no in-data detector (docs/dodatky-gap.md).
-- Anything consuming this table must read `crz_dodatok_unresolved` too.
CREATE TABLE IF NOT EXISTS crz_dodatok (
    dodatok_crz_id  BIGINT PRIMARY KEY,
    parent_crz_id   BIGINT NOT NULL,
    method          VARCHAR NOT NULL,   -- ref_id | ref_number_publisher
    confidence      DOUBLE  NOT NULL,   -- never 1.0: a link is an inference
    evidence        VARCHAR,
    publisher_ico   VARCHAR,
    child_subject   VARCHAR,
    child_amount    DOUBLE,             -- OBSERVED. Meaning not asserted.
    child_signed    DATE,
    parent_amount   DOUBLE,
    parent_signed   DATE,
    resolved_at     TIMESTAMP,
    provenance      VARCHAR NOT NULL DEFAULT 'observed'
        CHECK (provenance IN ('observed','mirrored','balance-estimated'))
);

-- The unmatched mass, measurable from day one (mirrors er_unresolved).
CREATE TABLE IF NOT EXISTS crz_dodatok_unresolved (
    dodatok_crz_id BIGINT PRIMARY KEY,
    ref_raw        VARCHAR,
    reason         VARCHAR NOT NULL,    -- self_reference | ambiguous | no_candidate
    note           VARCHAR,
    resolved_at    TIMESTAMP
);
