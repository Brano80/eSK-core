-- eSK schema v0 — registeruz (Register účtovných závierok) staging layer.
-- Fixed against REAL payloads (2026-07-11): ESET (IFRS filer -> PDFs only)
-- and Arca Capital Slovakia (Slovak-GAAP POD filer -> structured tables).
--
-- Key findings encoded here:
--   * DIČ (tax id) arrives per unit — SECOND join key besides IČO.
--   * IFRS + consolidated filers (i.e. the LARGEST companies) file PDFs:
--     vykaz.obsah is empty, numbers live in attachments (🔴 within a 🟢
--     source). ruz_report.has_structured marks which world a report is in;
--     ruz_attachment ledgers the PDFs for the future Gemma/OCR pipeline.
--   * Structured values are POSITIONAL arrays; meaning requires the template
--     (idSablony). Staging stores position + raw string + parsed number and
--     never interprets. Interpretation joins a template table later.
--   * Chain: unit 1—N zavierka (statement) 1—N vykaz (report).

CREATE TABLE IF NOT EXISTS ruz_unit (
    ruz_unit_id   BIGINT PRIMARY KEY,
    ico           VARCHAR,               -- join key to rpo_entity.ico (non-unique there!)
    dic           VARCHAR,               -- tax id — second resolution key
    name          VARCHAR,
    nace          VARCHAR,               -- skNace
    legal_form    VARCHAR,               -- CL000056-compatible (112, 121, ...)
    size_code     VARCHAR,               -- velkostOrganizacie
    ownership_type VARCHAR,              -- druhVlastnictva
    street        VARCHAR,
    municipality  VARCHAR,
    psc           VARCHAR,
    region_code   VARCHAR,               -- kraj (NUTS3)
    district_code VARCHAR,               -- okres (LAU1)
    sidlo_code    VARCHAR,               -- municipality statistical code
    established   DATE,
    consolidated  BOOLEAN,
    source_system VARCHAR,               -- zdrojDat: SUSR / FRSR
    last_modified DATE,                  -- datumPoslednejUpravy (delta sync)
    source VARCHAR NOT NULL DEFAULT 'registeruz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
        CHECK (provenance IN ('observed','mirrored','balance-estimated'))
);

CREATE TABLE IF NOT EXISTS ruz_statement (
    ruz_statement_id BIGINT PRIMARY KEY,
    ruz_unit_id      BIGINT,
    period_from      VARCHAR,            -- 'YYYY-MM' as delivered
    period_to        VARCHAR,
    compiled_to      DATE,               -- datumZostaveniaK
    statement_type   VARCHAR,            -- Riadna / Mimoriadna / Priebežná
    consolidated     BOOLEAN,            -- absent => individual (FALSE)
    date_filed       DATE,
    date_compiled    DATE,
    date_approved    DATE,
    auditor_report_date DATE,
    source_system    VARCHAR,
    last_modified    DATE,
    source VARCHAR NOT NULL DEFAULT 'registeruz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS ruz_report (
    ruz_report_id    BIGINT PRIMARY KEY,
    ruz_statement_id BIGINT,
    template_id      INTEGER,            -- idSablony: 699=POD, 709=IFRS-indiv, ...
    has_structured   BOOLEAN NOT NULL,   -- obsah.tabulky present?
    accessibility    VARCHAR,            -- pristupnostDat
    tax_office_code  VARCHAR,
    title_ico        VARCHAR,            -- titulnaStrana cross-check fields
    title_dic        VARCHAR,
    title_unit_type  VARCHAR,            -- typUctovnejJednotky (malá/veľká...)
    source_system    VARCHAR,
    last_modified    DATE,
    source VARCHAR NOT NULL DEFAULT 'registeruz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- Positional, register-faithful. (table_idx, position) locate the cell within
-- the template; value_raw is verbatim (may be ''); value_num is the parsed
-- number or NULL. Meaning = join (template_id, table_idx, position) to the
-- template definitions when the semantic layer lands.
CREATE TABLE IF NOT EXISTS ruz_report_value (
    ruz_report_id BIGINT NOT NULL,
    table_idx     INTEGER NOT NULL,
    table_name_sk VARCHAR,
    table_name_en VARCHAR,
    position      INTEGER NOT NULL,
    value_raw     VARCHAR,
    value_num     DOUBLE,
    source VARCHAR NOT NULL DEFAULT 'registeruz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

-- PDF ledger — input queue for the Gemma/OCR (🔴) pipeline.
CREATE TABLE IF NOT EXISTS ruz_attachment (
    ruz_report_id BIGINT NOT NULL,
    attachment_id BIGINT NOT NULL,
    name          VARCHAR,
    mime_type     VARCHAR,
    size_bytes    BIGINT,
    pages         INTEGER,
    language      VARCHAR,
    digest_sha256 VARCHAR,
    source VARCHAR NOT NULL DEFAULT 'registeruz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS ruz_raw (
    object_id   BIGINT,
    url         VARCHAR NOT NULL,
    path        VARCHAR NOT NULL,
    sha256      VARCHAR NOT NULL,
    fetched_at  TIMESTAMP NOT NULL
);
