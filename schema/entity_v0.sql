-- eSK entity schema v0 — RPO staging layer (register-faithful).
-- Design decisions (fixed against REAL payloads, 2026-07-11):
--   * PK is RPO internal id, NOT IČO: one IČO can map to several RPO records
--     (verified live: IČO 00151653 = SLSP bank + two terminated city branches).
--   * Everything temporal: names, addresses, legal forms, roles carry
--     valid_from/valid_to, mirroring the register's TimedEntry pattern.
--   * Register-faithful: rows say what the register says, including quirks
--     (e.g. stale duplicate deposit rows). Cleaning happens downstream in the
--     entity-resolution layer, never in staging.
--   * Provenance on every row: source, source_url, fetched_at, provenance
--     ('observed' for everything from RPO). License: CC-BY-4.0 ŠÚ SR.
--   * Canonical cross-register entity graph is deliberately NOT here — it
--     arrives with the second source (registeruz), keyed by entity resolution.

CREATE TABLE IF NOT EXISTS rpo_entity (
    rpo_id            BIGINT PRIMARY KEY,
    ico               VARCHAR,             -- current identifier value; NOT unique
    establishment     DATE,
    termination       DATE,
    source_register_code  VARCHAR,         -- CL010112: 1=Obchodný register, 7=občianske združenia, 18=orgán verejnej moci...
    source_register_name  VARCHAR,
    main_activity_nace    VARCHAR,         -- statisticalCodes.mainActivity.code (CL010579)
    main_activity_name    VARCHAR,
    esa2010_code      VARCHAR,             -- statisticalCodes.esa2010.code (CL010010) — the micro↔macro bridge
    esa2010_name      VARCHAR,
    stat_codes_actualization DATE,
    db_modification_date  DATE,            -- for incremental sync (dbModificationDateAfter)
    -- provenance block (uniform across all rpo_* tables)
    source            VARCHAR NOT NULL DEFAULT 'rpo',
    source_url        VARCHAR,
    fetched_at        TIMESTAMP,
    provenance        VARCHAR NOT NULL DEFAULT 'observed'
                      CHECK (provenance IN ('observed','mirrored','balance-estimated'))
);

CREATE TABLE IF NOT EXISTS rpo_entity_name (
    rpo_id      BIGINT NOT NULL,
    name        VARCHAR NOT NULL,
    valid_from  DATE,
    valid_to    DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpo_entity_identifier (
    rpo_id      BIGINT NOT NULL,
    ico         VARCHAR NOT NULL,
    valid_from  DATE,
    valid_to    DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpo_entity_address (
    rpo_id            BIGINT NOT NULL,
    formatted_address VARCHAR,
    street            VARCHAR,
    reg_number        INTEGER,
    building_number   VARCHAR,
    postal_code       VARCHAR,
    municipality      VARCHAR,
    municipality_code VARCHAR,
    country_code      VARCHAR,
    valid_from        DATE,
    valid_to          DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpo_entity_legal_form (
    rpo_id      BIGINT NOT NULL,
    code        VARCHAR,                   -- CL000056, e.g. 112 = s.r.o.
    name        VARCHAR,
    valid_from  DATE,
    valid_to    DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpo_entity_activity (
    rpo_id         BIGINT NOT NULL,
    description    VARCHAR,
    valid_from     DATE,
    valid_to       DATE,
    suspended_from DATE,
    suspended_to   DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- statutoryBodies + stakeholders unified: role_class distinguishes them.
-- A role-holder is a PERSON (person_* filled) or a COMPANY (company_* filled).
CREATE TABLE IF NOT EXISTS rpo_role (
    rpo_id            BIGINT NOT NULL,
    role_class        VARCHAR NOT NULL CHECK (role_class IN ('statutory','stakeholder')),
    role_type_code    VARCHAR,             -- CL010113 / CL010109
    role_type_name    VARCHAR,             -- Konateľ, Spoločník, Člen dozorného orgánu...
    person_formatted  VARCHAR,
    person_given      VARCHAR,             -- joined given names
    person_family     VARCHAR,             -- joined family names
    company_name      VARCHAR,
    company_ico       VARCHAR,
    addr_street       VARCHAR,
    addr_building     VARCHAR,
    addr_municipality VARCHAR,
    addr_municipality_code VARCHAR,
    addr_postal       VARCHAR,
    addr_country_code VARCHAR,
    valid_from        DATE,
    valid_to          DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS rpo_equity (
    rpo_id      BIGINT NOT NULL,
    amount      DOUBLE,                    -- 'value' in payload
    value_paid  DOUBLE,
    currency    VARCHAR,
    valid_from  DATE,
    valid_to    DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- Deposits (vklady) per owner. WARNING (observed live): register may keep
-- stale/duplicate rows (same person twice after a share transfer). Staging
-- keeps them verbatim; do NOT assume SUM(deposits) == equity.
CREATE TABLE IF NOT EXISTS rpo_deposit (
    rpo_id           BIGINT NOT NULL,
    person_formatted VARCHAR,
    company_name     VARCHAR,
    company_ico      VARCHAR,
    amount           DOUBLE,
    currency         VARCHAR,
    valid_from       DATE,
    valid_to         DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- Merger/succession lineage — free entity-resolution edges.
CREATE TABLE IF NOT EXISTS rpo_lineage (
    rpo_id      BIGINT NOT NULL,
    relation    VARCHAR NOT NULL CHECK (relation IN ('predecessor','successor')),
    other_ico   VARCHAR,
    other_name  VARCHAR,
    valid_from  DATE,
    source VARCHAR NOT NULL DEFAULT 'rpo', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- Raw-payload ledger: every parse is replayable from disk without re-fetching.
CREATE TABLE IF NOT EXISTS rpo_raw (
    rpo_id      BIGINT,
    url         VARCHAR NOT NULL,
    path        VARCHAR NOT NULL,          -- data/raw/rpo/<id-or-query>.json
    sha256      VARCHAR NOT NULL,
    fetched_at  TIMESTAMP NOT NULL
);
