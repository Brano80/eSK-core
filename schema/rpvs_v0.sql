-- eSK schema v0 — RPVS (Register partnerov verejného sektora). OBSERVED primary (MS SR).
-- Beneficial owners of everyone doing business with the state. OData v2 (verified 2026-07-16).
-- Firm↔owners join by partner_id (the register entry / číslo vložky).
-- rpvs_pvs.ico is the bridge to the entity graph (er_entity.ico_norm).

CREATE TABLE IF NOT EXISTS rpvs_pvs (          -- partner verejného sektora (the firm/person)
    pvs_id          INTEGER PRIMARY KEY,
    partner_id      INTEGER,                   -- register entry (join to rpvs_kuv.partner_id)
    obchodne_meno   VARCHAR,
    ico             VARCHAR,                   -- bridge to er_entity
    forma_osoby     VARCHAR,                   -- PravnickaOsoba | FyzickaOsoba
    meno            VARCHAR, priezvisko VARCHAR, datum_narodenia VARCHAR,  -- for natural-person partners
    platnost_od     VARCHAR, platnost_do VARCHAR,          -- ISO strings; PlatnostDo NULL = current
    source VARCHAR NOT NULL DEFAULT 'rpvs', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpvs_kuv (          -- konečný užívateľ výhod (beneficial owner)
    kuv_id                 INTEGER PRIMARY KEY,
    partner_id             INTEGER,
    meno VARCHAR, priezvisko VARCHAR, datum_narodenia VARCHAR,
    titul_pred VARCHAR, titul_za VARCHAR,
    je_verejny_cinitel     BOOLEAN,            -- COI GOLD: owner is a public official
    obchodne_meno VARCHAR, ico VARCHAR,
    statna_prislusnost     VARCHAR,            -- nationality (foreign-owner signal)
    statna_prislusnost_kod VARCHAR,
    platnost_od VARCHAR, platnost_do VARCHAR,  -- PlatnostDo NULL = current owner
    source VARCHAR NOT NULL DEFAULT 'rpvs', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpvs_raw (          -- verbatim OData pages: replay any parse offline (raw-before-parse)
    page_url    VARCHAR PRIMARY KEY,           -- exact fetched URL incl. $skiptoken (idempotent re-crawl key)
    collection  VARCHAR NOT NULL,              -- 'pvs' | 'kuv'
    page_no     INTEGER,                       -- 1-based page index within the crawl
    row_count   INTEGER,                       -- rows in doc.value on this page
    next_link   VARCHAR,                       -- @odata.nextLink (NULL on the last page)
    body        VARCHAR NOT NULL,              -- the JSON page, byte-faithful
    source VARCHAR NOT NULL DEFAULT 'rpvs',
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);
