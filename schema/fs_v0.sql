-- Konektor A — Finančná správa (opendata) — vrstva KVALITY DODÁVATEĽA.
-- Viď docs/connector-a-fs.md. IČO-kľúčové, DATOVANÉ, ZDROJOVANÉ atribúty pripojené
-- k dodávateľom v matici tokov. NEUTRÁLNE fakty pre človeka na preskúmanie —
-- engine nerobí závery a nič nehodnotí.
--
-- DPIA: neukladáme ŽIADNE osobné identifikátory (meno/adresa FO). Len IČO-kľúčový
-- podnikateľský atribút. Čisté-FO riadky (bez IČO) sa iba spočítajú v fs_ingest_log.
--
-- Snapshoty: FS zoznamy sú stav k dňu sťahovania, nie história. Každý odber nesie
-- snapshot_date; história vzniká hromadením snapshotov, nikdy prepisom.

-- Daňoví dlžníci (ds_dsdd.zip, §52/1a). Iba subjekty s IČO; suma nedoplatku k dňu.
CREATE TABLE IF NOT EXISTS fs_tax_debtor (
    ico            VARCHAR NOT NULL,   -- kanonické IČO (sql_norm_ico), PO alebo živnostník
    snapshot_date  DATE    NOT NULL,   -- stav zoznamu k tomuto dňu (nie história)
    debt_amount    DOUBLE,             -- úhrnná výška daňových nedoplatkov (>170 €)
    source_url     VARCHAR NOT NULL,   -- konkrétny ZIP
    fetched_at     TIMESTAMP NOT NULL,
    provenance     VARCHAR NOT NULL DEFAULT 'observed',
    PRIMARY KEY (ico, snapshot_date)
);

-- Stav DPH: zlučuje „dôvody na zrušenie registrácie" (ds_dphz, §52/6) a
-- „vymazaní platitelia" (ds_dphv, §52/8). status rozlišuje, ktorý zoznam.
CREATE TABLE IF NOT EXISTS fs_vat_status (
    ico            VARCHAR NOT NULL,   -- kanonické IČO
    ic_dph         VARCHAR,            -- IČ DPH (identifikačné číslo pre daň)
    status         VARCHAR NOT NULL,   -- 'dereg_grounds' (§52/6) | 'deleted' (§52/8)
    publish_date   DATE,               -- dátum zverejnenia v zozname
    reason_year    INTEGER,            -- kalendárny rok, v ktorom nastali dôvody
    delete_date    DATE,               -- dátum výmazu (len 'deleted')
    snapshot_date  DATE    NOT NULL,
    source_url     VARCHAR NOT NULL,
    fetched_at     TIMESTAMP NOT NULL,
    provenance     VARCHAR NOT NULL DEFAULT 'observed',
    PRIMARY KEY (ico, status, snapshot_date)
);

-- Index daňovej spoľahlivosti (kategória 194, §52/18). index_class je ako ho
-- publikuje FS (spoľahlivý / vysoko spoľahlivý / nespoľahlivý) — nie naša škála.
CREATE TABLE IF NOT EXISTS fs_reliability_index (
    ico            VARCHAR NOT NULL,
    index_class    VARCHAR,            -- doslovná hodnota od FS, neprekladáme
    valid_from     DATE,               -- odkedy index platí (ak zoznam uvádza)
    snapshot_date  DATE    NOT NULL,
    source_url     VARCHAR NOT NULL,
    fetched_at     TIMESTAMP NOT NULL,
    provenance     VARCHAR NOT NULL DEFAULT 'observed',
    PRIMARY KEY (ico, snapshot_date)
);

-- Audit každého odberu: koľko riadkov prišlo, koľko PO/živnosť s IČO sa uložilo,
-- koľko čistých-FO (bez IČO) sa PRESKOČILO (spočítané, neuložené — DPIA). Robí
-- z „preskočili sme osobné riadky" pomenovanú známu-neznámu, nie tichú stratu.
CREATE TABLE IF NOT EXISTS fs_ingest_log (
    dataset        VARCHAR NOT NULL,   -- 'tax_debtor' | 'vat_dereg' | 'vat_deleted' | 'reliability'
    snapshot_date  DATE    NOT NULL,
    rows_total     INTEGER NOT NULL,
    rows_with_ico  INTEGER NOT NULL,   -- uložené
    rows_fo_no_ico INTEGER NOT NULL,   -- preskočené (osobné, neuložené)
    source_url     VARCHAR NOT NULL,
    fetched_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (dataset, snapshot_date)
);

-- VAT as-of anotácia (refinement A): pozorované § 5b platby dodávateľovi rozdelené
-- podľa toho, či padli PO dátume účinnosti jeho VAT statusu (delete_date pri
-- 'deleted', publish_date pri 'dereg_grounds'). Granularita = rok (flow_cell je
-- ročný); platby v ROKU účinnosti idú do 'ambiguous' — nikdy sa nehádajú. Neutrálny
-- časovo zarovnaný fakt; engine nerobí závery.
CREATE TABLE IF NOT EXISTS flow_vat_asof (
    payee_ico      VARCHAR NOT NULL,
    status         VARCHAR NOT NULL,   -- 'dereg_grounds' | 'deleted'
    effective_date DATE,               -- delete_date (deleted) | publish_date (dereg_grounds)
    eur_after      DOUBLE,             -- Σ platby v rokoch PO roku účinnosti (naprieč rokmi)
    eur_before     DOUBLE,             -- Σ platby v rokoch PRED rokom účinnosti
    eur_ambiguous  DOUBLE,             -- Σ platby v roku účinnosti (al. bez dátumu) — nehádame
    n_after        INTEGER,            -- počet faktúr v 'after'
    snapshot_date  DATE,               -- z ktorého FS snapshotu status pochádza
    derived_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (payee_ico, status)
);
