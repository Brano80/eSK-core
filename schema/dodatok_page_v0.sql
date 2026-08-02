-- eSK schema v0 — amendments read off the contract's own crz.gov.sk page.
--
-- WHY A SEPARATE TABLE FROM crz_dodatok: provenance differs at the root.
-- `crz_dodatok` holds links MINED from the dumps' `ref` field — structure, mostly
-- without amounts. This table holds rows OBSERVED on the register's own page,
-- with authoritative amounts. Mixing them would blur what a figure rests on, so
-- `amount_effective` takes its money from here and its structure from there.
--
-- Verified 2026-07-21: amendment records carry their own crz_id (visible in the
-- page link, e.g. /10429308-sk/dodatok-c-1/) and are NOT emitted in the daily
-- export. Control: for dump 2025-12-23 both parent contracts are present and the
-- amendment published the same day, id 11797555, is absent. Our parser drops
-- nothing; the export omits the class.
--
-- The identity this table serves (settled 2026-07-21, 4 of 5 exact):
--     celkova = zmluvne_dohodnuta + SUM(amount_eur)
-- Keyed on (parent, position), NOT on dodatok_crz_id. Some rows carry no link
-- and therefore no id; keying on the id silently dropped them and made the header
-- (n_dodatkov) disagree with the rows -- 4 of the first 109 contracts lost
-- amendments that way, one of which then looked "unexplained" when it was a clean
-- delta (D-023). Position always exists, so nothing is lost.
CREATE TABLE IF NOT EXISTS crz_dodatok_page (
    parent_crz_id  BIGINT NOT NULL,
    poradie        INTEGER NOT NULL,     -- position in the page table, 1-based
    dodatok_crz_id BIGINT,               -- from the page link; NULL when absent
    cislo          VARCHAR,              -- "Dodatok č. 1", verbatim
    nazov          VARCHAR,
    amount_eur     DOUBLE,               -- "Cena s DPH" — signed; credits are negative
    date_published DATE,                 -- the page's own date column
    dodavatel      VARCHAR,
    objednavatel   VARCHAR,
    page_url       VARCHAR,
    fetched_at     TIMESTAMP,
    provenance     VARCHAR NOT NULL DEFAULT 'observed'
        CHECK (provenance IN ('observed','mirrored','balance-estimated')),
    PRIMARY KEY (parent_crz_id, poradie)
);

-- Per-contract header: both page amounts + whether the identity reconciles.
CREATE TABLE IF NOT EXISTS crz_contract_page (
    crz_id            BIGINT PRIMARY KEY,
    zmluvne_dohodnuta DOUBLE,
    celkova           DOUBLE,
    n_dodatkov        INTEGER,
    sum_dodatkov      DOUBLE,
    residual          DOUBLE,            -- celkova - (dohodnuta + sum), raw arithmetic
    reconciles        BOOLEAN,           -- the DELTA check only. FALSE does not mean
                                         -- "broken": it means the delta rule is not
                                         -- the one in play. Read value_rule instead.
    fetched_at        TIMESTAMP,
    provenance        VARCHAR NOT NULL DEFAULT 'observed'
);

-- Raw-before-parse ledger, so any parse is replayable without re-fetching.
CREATE TABLE IF NOT EXISTS crz_page_raw (
    crz_id     BIGINT PRIMARY KEY,
    url        VARCHAR NOT NULL,
    sha256     VARCHAR NOT NULL,
    body       VARCHAR NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- Permanent fetch failures (D-018). Without this a 404 is retried on every run.
CREATE TABLE IF NOT EXISTS crz_page_failed (
    crz_id      BIGINT PRIMARY KEY,
    http_status INTEGER,
    reason      VARCHAR,
    permanent   BOOLEAN NOT NULL DEFAULT TRUE,
    tried_at    TIMESTAMP NOT NULL
);

-- Classification of how each published total was formed (engine.dodatky).
-- Added after `reconciles` alone proved misleading: it reported 57 of 109
-- contracts as failing when only 37 are actually unexplained — the other 20
-- follow restatement / not_recomputed / undisclosed rules (D-025).
ALTER TABLE crz_contract_page ADD COLUMN IF NOT EXISTS value_rule VARCHAR;
ALTER TABLE crz_contract_page ADD COLUMN IF NOT EXISTS value_eur DOUBLE;
ALTER TABLE crz_contract_page ADD COLUMN IF NOT EXISTS value_confidence DOUBLE;

-- Which targeting strategy first pulled this contract. Without it the staging DB
-- is a mixture of a value-ordered population and a random one, and no share
-- computed over the whole table means anything (D-026 is the same mistake one
-- level up). Any published rate must be filtered to one strategy.
ALTER TABLE crz_contract_page ADD COLUMN IF NOT EXISTS strategy VARCHAR;

-- Validation of the search listing's "Doplnená" marker against contracts whose
-- amendment status we already established by fetching their page. Kept as data,
-- not as a claim in a document: the marker decides whether full amendment
-- coverage costs ~7 days or ~95 days, so its accuracy has to be measurable and
-- re-measurable, and a row not found in the listing is INCONCLUSIVE rather than
-- a failure of the marker.
CREATE TABLE IF NOT EXISTS doplnena_check (
    crz_id      BIGINT PRIMARY KEY,
    expected    BOOLEAN NOT NULL,   -- from the contract page: n_dodatkov > 0
    observed    BOOLEAN,            -- the listing marker; NULL when not found
    found       BOOLEAN NOT NULL,
    n_rows      INTEGER,            -- rows the search returned (numbers repeat)
    checked_at  TIMESTAMP NOT NULL
);

-- Index of amended contracts, harvested from CRZ's own /doplnene-zmluvy/ listing.
--
-- What it buys the engine: a POPULATION. Today `amount_total` is silently a lower
-- bound on amended contracts and nothing marks which ones those are, so the twin
-- cannot say what it does not know. With this index every contract can be
-- reported as amended / not amended, and for amended ones as value-known or
-- value-not-published (postmortem F-1: declare completeness, refuse ratios built
-- on incomplete ground).
--
-- Validated 2026-07-22 before building: the listing marker caught 124 of 124
-- amended contracts, 0 missed (95% CI on sensitivity 97.0-100%).
CREATE TABLE IF NOT EXISTS crz_amended_index (
    crz_id        BIGINT PRIMARY KEY,
    period        VARCHAR,            -- 'YYYY-MM' slice it was found in
    listed_at     TIMESTAMP NOT NULL,
    provenance    VARCHAR NOT NULL DEFAULT 'observed'
);

-- Harvest progress, one row per month. Resumability lives here, not in a counter:
-- a month is only `done` when its last page came back short, so an interrupted
-- run never leaves a month half-read and marked complete.
CREATE TABLE IF NOT EXISTS crz_amended_progress (
    period      VARCHAR PRIMARY KEY,  -- 'YYYY-MM'
    pages_read  INTEGER NOT NULL DEFAULT 0,
    n_contracts INTEGER NOT NULL DEFAULT 0,
    complete    BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMP NOT NULL
);

-- Window-level harvest resume (D-061). Per-MONTH resume above was too coarse: a
-- heavy month that cannot finish in one run (2020-04 ≈ 15.5k rows ≈ 780 pages ≈
-- ~20h at the browser tarpit) never marks complete, so the next run restarts it
-- from page 0 — it could never advance. This records each date window's outcome:
--   'done'  = a page came back SHORT here → nothing left, never re-walk it;
--   'split' = the window hit the page cap and was bisected → on resume, descend
--             straight to its children instead of re-paging its first cap pages.
-- Blocked single-day windows are deliberately NOT recorded, so they retry. With
-- this, an interrupted month resumes exactly where it stopped.
CREATE TABLE IF NOT EXISTS crz_amended_window (
    date_from  DATE NOT NULL,        -- window start (od); `do` is a reserved word
    date_to    DATE NOT NULL,        -- window end (do)
    status     VARCHAR NOT NULL CHECK (status IN ('done','split')),
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (date_from, date_to)
);
