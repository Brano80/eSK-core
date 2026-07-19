-- eSK schema v0 — CRZ (Centrálny register zmlúv) staging layer.
-- Fixed against a REAL daily dump (2026-07-10.zip, probed on the runner
-- machine 2026-07-11; 2,242 records, flat legacy XML).
--
-- Encoded findings:
--   * Dumps are DIFFS: a contract appears whenever anything about it changed
--     (live example: a 2012 contract re-emitted because its attachment
--     changed). Loading is therefore upsert-by-crz_id; last dump wins.
--   * Field-suffix quirk: unsuffixed <ico>/<sidlo> belong to PARTY 2 (zs2);
--     <ico1>/<sidlo1> belong to PARTY 1 (zs1). Mapped explicitly here.
--   * Null dates arrive as '0000-00-00' -> NULL. Timestamps as 'Y-m-d H:M:S'.
--   * Parties may be natural persons; some carry an IČO (živnostník — live
--     example zs2). party*_ico is the join key to rpo_entity when present.
--   * Roles (objednávateľ vs dodávateľ) are NOT explicit in the dump XML —
--     party1/party2 stay positional; role inference is downstream work.
--   * suma_zmluva vs suma_spolu: contract amount vs total incl. amendments
--     (interpretation per CRZ docs; both stored verbatim).

CREATE TABLE IF NOT EXISTS crz_contract (
    crz_id           BIGINT PRIMARY KEY,        -- <ID>; page = crz.gov.sk/zmluva/{ID}
    contract_number  VARCHAR,                   -- <nazov> (often the internal number)
    subject          VARCHAR,                   -- <predmet>
    party1_name      VARCHAR,                   -- <zs1>
    party1_ico       VARCHAR,                   -- <ico1>  (quirk: suffixed = party1)
    party1_seat      VARCHAR,                   -- <sidlo1>
    party2_name      VARCHAR,                   -- <zs2>
    party2_ico       VARCHAR,                   -- <ico>   (quirk: unsuffixed = party2)
    party2_seat      VARCHAR,                   -- <sidlo>
    rezort_code      VARCHAR,                   -- <rezort> numeric org code
    status_code      VARCHAR,                   -- <stav>
    type_code        VARCHAR,                   -- <typ>
    druh_code        VARCHAR,                   -- <druh>
    zdroj_code       VARCHAR,                   -- <zdroj>
    secondary_id     VARCHAR,                   -- <id> (lowercase; role unclear, kept)
    date_signed      DATE,                      -- <datum>
    date_published   TIMESTAMP,                 -- <datum_zverejnene>
    date_effective   DATE,                      -- <datum_ucinnost>
    date_valid_until DATE,                      -- <datum_platnost_do>; 0000-00-00 -> NULL
    amount_contract  DOUBLE,                    -- <suma_zmluva>
    amount_total     DOUBLE,                    -- <suma_spolu>
    note             VARCHAR,                   -- <poznamka>
    note_change      VARCHAR,                   -- <poznamka_zmena>
    internal_note    VARCHAR,                   -- <internapozn>
    description      VARCHAR,                   -- <popis>
    subject_desc     VARCHAR,                   -- <popis_predmetu>
    effect_text      VARCHAR,                   -- <text_ucinnost>
    uvo_ref          VARCHAR,                   -- <uvo> — procurement linkage
    ref              VARCHAR,                   -- <ref>
    confirmation_file VARCHAR,                  -- <potvrdenie>
    potv_request     VARCHAR,                   -- <potv_ziadost>
    potv_date        DATE,                      -- <potv_datum>
    changed_at       TIMESTAMP,                 -- <chan> — diff-dump trigger
    dump_date        DATE,                      -- which daily dump delivered this row
    source VARCHAR NOT NULL DEFAULT 'crz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
        CHECK (provenance IN ('observed','mirrored','balance-estimated'))
);

-- Contract PDFs — input queue for the Gemma/OCR (🔴) full-text pipeline.
-- Suffix quirk mirrored verbatim: dokument/velkost vs dokument1/velkost1.
CREATE TABLE IF NOT EXISTS crz_attachment (
    crz_id          BIGINT NOT NULL,
    attachment_id   BIGINT,                     -- <priloha><ID>
    name            VARCHAR,                    -- <priloha><nazov>
    file_name       VARCHAR,                    -- <dokument1> (the actual PDF)
    file_size       BIGINT,                     -- <velkost1>
    file_name_alt   VARCHAR,                    -- <dokument> (usually empty)
    file_size_alt   BIGINT,                     -- <velkost>
    changed_at      TIMESTAMP,                  -- <chan>
    dump_date       DATE,
    source VARCHAR NOT NULL DEFAULT 'crz', source_url VARCHAR,
    fetched_at TIMESTAMP, provenance VARCHAR NOT NULL DEFAULT 'observed'
);

CREATE TABLE IF NOT EXISTS crz_raw (
    dump_date   DATE NOT NULL,
    url         VARCHAR NOT NULL,
    path        VARCHAR NOT NULL,
    sha256      VARCHAR NOT NULL,
    n_records   INTEGER,
    fetched_at  TIMESTAMP NOT NULL
);

-- Upsert path needs this: DELETE-by-crz_id on a growing, unindexed attachment
-- table was a full scan per contract (found live: backfill ~13 s/dump).
CREATE INDEX IF NOT EXISTS idx_crz_attachment_crz_id ON crz_attachment (crz_id);
