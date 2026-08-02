-- Money-flow reconciliation layer — M0 (observed-only, gated).
-- See docs/reconciliation-milestone.md. This is the from-whom-to-whom matrix of
-- realised public payments, reconciled against independent margins:
--   row (source) = a body's budget outturn Eᵢ (rozpocet.sk, mirrored)
--   col (sink)   = a firm's filed turnover Tⱼ (registeruz, observed)
-- M0 estimates nothing. Residuals are LABELLED; violations are SURFACED; a cell
-- without a source and a sink never exists.

-- The matrix. One row per (year, payer, payee, provenance) so observed euros and
-- name-bridged (derived) euros stay separable, never summed into one figure
-- without saying so.
CREATE TABLE IF NOT EXISTS flow_cell (
    period_year   INTEGER NOT NULL,
    payer_ico     VARCHAR NOT NULL,   -- SOURCE: the public body (objednávateľ)
    payee_ico     VARCHAR NOT NULL,   -- SINK key actually used (published or bridged)
    payee_entity  BIGINT,             -- resolved entity_id, NULL if not in er_entity yet
    eur           DOUBLE  NOT NULL,   -- Σ realised § 5b euros, storno excluded
    n_invoices    INTEGER NOT NULL,
    provenance    VARCHAR NOT NULL,   -- 'observed' | 'name_match'
    derived_at    TIMESTAMP NOT NULL,
    PRIMARY KEY (period_year, payer_ico, payee_ico, provenance)
);

-- Row control Eᵢ — a body's actual total expenditure for the year.
CREATE TABLE IF NOT EXISTS flow_margin_row (
    period_year       INTEGER NOT NULL,
    chapter_code      VARCHAR NOT NULL,  -- rozpocet.sk kodOrganizácie (the natural key)
    payer_ico         VARCHAR,           -- filled by chapter→IČO mapping; NULL until then
    chapter_name      VARCHAR,
    total_expenditure DOUBLE,            -- Eᵢ: SKUTOCNOSŤ of the expenditure row
    goods_services    DOUBLE,            -- M1: EKV 630 actual (the invoiced part)
    capital           DOUBLE,            -- M1: EKV 700 actual (also invoiced)
    source            VARCHAR NOT NULL DEFAULT 'rozpocet.sk',
    provenance        VARCHAR NOT NULL DEFAULT 'mirrored',
    derived_at        TIMESTAMP NOT NULL,
    PRIMARY KEY (period_year, chapter_code)
);

-- Column control Tⱼ — a firm's filed turnover, the independent sink bound.
CREATE TABLE IF NOT EXISTS flow_margin_col (
    period_year   INTEGER NOT NULL,
    payee_entity  BIGINT NOT NULL,
    payee_ico     VARCHAR,
    turnover      DOUBLE,             -- Tⱼ
    source        VARCHAR NOT NULL DEFAULT 'registeruz',
    provenance    VARCHAR NOT NULL DEFAULT 'observed',
    derived_at    TIMESTAMP NOT NULL,
    PRIMARY KEY (period_year, payee_entity)
);

-- The gate's output. One line per axis-key: what the matrix shows, the independent
-- control, the labelled residual, and a status. Rebuilt each run (DELETE + INSERT).
CREATE TABLE IF NOT EXISTS flow_reconciliation (
    period_year  INTEGER NOT NULL,
    axis         VARCHAR NOT NULL,    -- 'row' (payer) | 'col' (payee)
    key_ico      VARCHAR,
    key_entity   BIGINT,
    key_label    VARCHAR,
    observed     DOUBLE NOT NULL,     -- Σ cells on this line (observed + derived)
    observed_derived DOUBLE,          -- of which name-bridged
    control      DOUBLE,              -- the bound: M1 purchasable (630+700), or Tⱼ
    control_total DOUBLE,             -- M1: full expenditure, for context
    control_basis VARCHAR,            -- 'purchasable' | 'total' | 'turnover'
    residual     DOUBLE,              -- control - observed
    status       VARCHAR NOT NULL,    -- 'ok' | 'VIOLATION' | 'no_control'
    note         VARCHAR,
    derived_at   TIMESTAMP NOT NULL
);

-- rozpocet.sk organisation tree, flattened: every org → the chapter it rolls up
-- to. Keyed by name (the tree has no IČO). Feeds the payer→chapter rollup.
CREATE TABLE IF NOT EXISTS flow_org (
    org_name     VARCHAR,
    name_norm    VARCHAR,
    chapter_code VARCHAR,
    chapter_name VARCHAR
);

-- M2.1: the macro bond. The observed §5b total for a year vs the NATIONAL-ACCOUNTS
-- figure for government purchases (Eurostat: gov intermediate consumption P.2 +
-- gross fixed capital formation P.51g). observed ≤ macro is expected; the gap is
-- the unobserved part (below-threshold + non-catalogued bodies). This is where the
-- micro ledger and the macro accounts check each other.
CREATE TABLE IF NOT EXISTS flow_macro (
    period_year     INTEGER PRIMARY KEY,
    macro_purchases DOUBLE,           -- P.2 + P.51g, EUR (the control)
    observed        DOUBLE NOT NULL,  -- Σ flow_cell.eur for the year
    residual        DOUBLE,           -- macro - observed (unobserved gov purchases)
    coverage        DOUBLE,           -- observed / macro
    status          VARCHAR NOT NULL, -- 'ok' | 'VIOLATION' | 'no_control'
    note            VARCHAR,
    source          VARCHAR NOT NULL DEFAULT 'eurostat gov_10a_main (P.2+P.51g)',
    provenance      VARCHAR NOT NULL DEFAULT 'mirrored',
    derived_at      TIMESTAMP NOT NULL
);

-- M2.0: the observed matrix collapsed onto the payee's ESA2010 sector — the state's
-- § 5b spending by counterparty sector. 'unknown' where the supplier has no sector
-- (not in the RPO mirror yet), a named gap, never dropped. Sector totals + unknown
-- must equal the observed cell total for the year (the collapse loses no euro).
CREATE TABLE IF NOT EXISTS flow_sector (
    period_year  INTEGER NOT NULL,
    chapter_code VARCHAR,             -- payer chapter; 'unmapped' when the payer maps nowhere
    sector       VARCHAR NOT NULL,    -- 'S.11'|'S.12'|'S.13'|'S.14'|'S.15'|'unknown'
    eur          DOUBLE NOT NULL,
    eur_derived  DOUBLE,              -- of which name-bridged (derived)
    n_cells      INTEGER NOT NULL,
    derived_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (period_year, chapter_code, sector)
);

-- The rollup: each paying body (ministry OR subordinate org) → its budget chapter.
-- This is what lets § 5b payments published by DataCentrum, Štátna pokladnica, …
-- reconcile against the MF chapter, not vanish as unmatched.
CREATE TABLE IF NOT EXISTS flow_payer_chapter (
    payer_ico    VARCHAR PRIMARY KEY,
    chapter_code VARCHAR,            -- NULL when the payer maps to no chapter
    chapter_name VARCHAR,
    matched_name VARCHAR,
    provenance   VARCHAR NOT NULL,   -- 'name+tree' | 'ambiguous' | 'unmatched'
    derived_at   TIMESTAMP NOT NULL
);
