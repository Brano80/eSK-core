-- eSK schema v0 — invoices (faktúry) from the typed "publikačné minimum" dataset.
-- OBSERVED primary: each public body publishes its own § 5b(1)(b) invoice dataset
-- (CSV/XML, DCAT-AP-SK catalogued). Verified live on opendata.mfsr.sk 2026-07-19.
--
-- Why this table matters: CRZ carries SIGNED CONTRACT values (commitments). These
-- rows carry REALISED PAYMENTS (datum_uhrady), so they are what turns the ordinal
-- "state-contract intensity" into a real euro share. Register-faithful: source
-- column names are mirrored, quirks kept, nothing is cleaned here.
--
-- CAREFUL: `zmluva_id` is the PUBLISHER'S OWN contract number (e.g. 1514000002),
-- NOT a crz_id. Linking a payment to its CRZ contract is a matching problem, not
-- a join. One invoice may reference SEVERAL contracts ("1514000002, 1514000005"),
-- so the value is stored verbatim and never parsed into a foreign key here.
CREATE TABLE IF NOT EXISTS faktura (
    faktura_uid     VARCHAR PRIMARY KEY,   -- objednavatel_ico || '|' || faktura_id
    faktura_id      VARCHAR,               -- FakturaID, verbatim
    zmluva_id       VARCHAR,               -- publisher's own contract no. (see above)
    objednavka_id   VARCHAR,
    zalohova        BOOLEAN,               -- ZalohovaFaktura (advance invoice)

    objednavatel_nazov VARCHAR,            -- the PAYING public body
    objednavatel_ico   VARCHAR,
    dodavatel_nazov    VARCHAR,            -- the supplier being paid
    dodavatel_ico      VARCHAR,            -- bridge to er_entity.ico_norm
    dodavatel_pravna_forma_kod  VARCHAR,
    dodavatel_priznak_fo        BOOLEAN,   -- natural person supplier

    plnenie_popis   VARCHAR,
    hodnota         DOUBLE,                -- FakturaPlnenieHodnota (source currency)
    mena            VARCHAR,
    s_dph           BOOLEAN,               -- PriznakSDph: amount includes VAT
    hodnota_eur     DOUBLE,                -- FakturaPlnenieHodnotaEur — the money column

    datum_dorucenia DATE,
    datum_uctovania DATE,
    datum_uhrady    DATE,                  -- THE PAYMENT DATE
    storno          BOOLEAN,               -- PriznakStorna: cancelled -> exclude in analysis

    source VARCHAR NOT NULL DEFAULT 'publikacne-minimum', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
        CHECK (provenance IN ('observed','mirrored','balance-estimated'))
);

-- Raw ledger: every fetched dataset file, so any parse is replayable offline.
CREATE TABLE IF NOT EXISTS faktura_raw (
    url         VARCHAR PRIMARY KEY,
    publisher   VARCHAR,
    sha256      VARCHAR NOT NULL,
    n_records   INTEGER,
    body        VARCHAR NOT NULL,          -- the file, verbatim
    fetched_at  TIMESTAMP NOT NULL,
    provenance  VARCHAR NOT NULL DEFAULT 'observed'
);

-- Link from a realised payment to the contract it settles.
--
-- The obvious join is DEAD (spike 2026-07-22): faktura.zmluva_id is the
-- publisher's internal accounting number, a different scheme from the
-- contract_number it files in CRZ — ŠP's invoice "1514000002" matches nothing.
-- So a payment is tied to a contract by the PARTY PAIR (buyer IČO + supplier
-- IČO), disambiguated by amount and date when the pair has several contracts.
-- Measured ceiling: 56% of CRZ party-pairs carry exactly one contract, so those
-- resolve cleanly; the rest need a tiebreak or are refused. confidence < 1.0
-- always, and an ambiguous payment gets NO link rather than a guessed one.
CREATE TABLE IF NOT EXISTS faktura_contract_link (
    faktura_uid   VARCHAR PRIMARY KEY,
    crz_id        BIGINT,             -- NULL = deliberately unresolved
    method        VARCHAR NOT NULL,   -- pair_unique | pair_amount_date | none
    confidence    DOUBLE,             -- NULL when unresolved
    n_candidates  INTEGER,            -- contracts the party-pair offered
    evidence      VARCHAR,
    linked_at     TIMESTAMP NOT NULL,
    provenance    VARCHAR NOT NULL DEFAULT 'derived'
        CHECK (provenance IN ('observed','mirrored','balance-estimated','derived'))
);
