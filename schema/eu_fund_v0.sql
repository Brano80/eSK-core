-- Konektor B — eurofondy (ITMS2014+ v2 API). EU-fond TOK, IČO-kľúč na er_entity.
-- Viď docs/connector-b-eufondy.md. Neutrálne; provenancia per riadok. DPIA: ukladáme
-- len IČO/DIČ + biznis polia, NIKDY adresu subjektu (obec/psc/ulica).

-- Projekty (grant záväzok): projekt → prijímateľ (IČO) → zazmluvnená suma NFP.
CREATE TABLE IF NOT EXISTS eu_project (
    kod              VARCHAR PRIMARY KEY,  -- ITMS kód projektu
    itms_id          BIGINT,
    nazov            VARCHAR,
    cislo_zmluvy     VARCHAR,              -- väzba na CRZ zmluvu o NFP
    prijimatel_ico   VARCHAR,              -- kanonické IČO prijímateľa
    suma_zazmluvnena DOUBLE,               -- zazmluvnená NFP (záväzok)
    stav             VARCHAR,              -- 'vrealizacii' | 'ukoncene' | ITMS stav
    vyzva_kod        VARCHAR,
    datum_ucinnosti_zmluvy DATE,
    source           VARCHAR NOT NULL DEFAULT 'itms2014_v2',
    fetched_at       TIMESTAMP NOT NULL,
    provenance       VARCHAR NOT NULL DEFAULT 'observed'
);

-- Účtovné doklady (realizovaný tok): vlastník (prijímateľ) → dodávateľ → suma → dátum.
-- EU-strana §5b: kde EU-fond peniaze reálne tiekli na úrovni dodávateľa.
-- D-064: dátumy nesie LEN detail endpoint /v2/uctovneDoklady/{id}, nie bulk list.
-- datum_uhrady (dátum úhrady) aj datum_vyhotovenia (dátum vyhotovenia dokladu) sa
-- dopĺňajú detail back-harvestom (scripts/harvest_eu_dates.py) — oba 'observed',
-- nič sa neodhaduje. Bulk list ich nemá → po čistom bulk odbere ostávajú NULL.
CREATE TABLE IF NOT EXISTS eu_payment_doc (
    itms_id        BIGINT PRIMARY KEY,
    cislo_dokladu  VARCHAR,
    vlastnik_ico   VARCHAR,               -- prijímateľ, ktorý platí (payer)
    dodavatel_ico  VARCHAR,               -- dodávateľ, ktorý prijíma (payee)
    celkova_vyska  DOUBLE,
    datum_uhrady        DATE,             -- dátum úhrady (z detailu; NULL pre interné doklady)
    datum_vyhotovenia   DATE,             -- dátum vyhotovenia dokladu (z detailu)
    projekt_kod    VARCHAR,               -- väzba na eu_project
    typ            VARCHAR,
    source         VARCHAR NOT NULL DEFAULT 'itms2014_v2',
    fetched_at     TIMESTAMP NOT NULL,
    provenance     VARCHAR NOT NULL DEFAULT 'observed'
);
-- migrácia existujúcej hlavnej DB (bulk odber predchádzal D-064): idempotentné.
ALTER TABLE eu_payment_doc ADD COLUMN IF NOT EXISTS datum_vyhotovenia DATE;

-- Nezrovnalosti — NEUTRÁLNA sekundárna vrstva: zdrojovaný, datovaný fakt; engine nerobí závery.
CREATE TABLE IF NOT EXISTS eu_irregularity (
    kod               VARCHAR PRIMARY KEY,
    itms_id           BIGINT,
    dlznik_ico        VARCHAR,            -- subjekt-dlžník (SubjektLink)
    projekt_kod       VARCHAR,
    celkova_suma      DOUBLE,
    suma_na_vymahanie DOUBLE,
    datum_zistenia    DATE,
    druh              VARCHAR,
    stav              VARCHAR,
    source            VARCHAR NOT NULL DEFAULT 'itms2014_v2',
    fetched_at        TIMESTAMP NOT NULL,
    provenance        VARCHAR NOT NULL DEFAULT 'observed'
);

-- Audit odberu (DPIA: koľko riadkov, s IČO, bez IČO).
CREATE TABLE IF NOT EXISTS eu_ingest_log (
    dataset       VARCHAR NOT NULL,
    rows_total    INTEGER NOT NULL,
    rows_with_ico INTEGER NOT NULL,
    rows_no_ico   INTEGER NOT NULL,
    fetched_at    TIMESTAMP NOT NULL,
    PRIMARY KEY (dataset, fetched_at)
);

-- Resumable odber: posledný minId per endpoint (staging-only, nemerguje sa do hlavnej).
CREATE TABLE IF NOT EXISTS eu_harvest_progress (
    endpoint    VARCHAR PRIMARY KEY,
    last_min_id BIGINT NOT NULL,
    updated_at  TIMESTAMP NOT NULL
);
