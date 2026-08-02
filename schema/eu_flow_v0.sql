-- E0 — EU tok cez bránu (obdoba M0 + M2.0 pre EU-kanál). Z eu_payment_doc
-- (vlastník/prijímateľ → dodávateľ → suma) staviame gated maticu kto-komu:
-- zdroj = odtok, doklady bez IČO/sumy idú do POMENOVANEJ exclusion pile, nič sa
-- nevymýšľa. Provenancia 'observed'. Suma je HRUBÝ objem dokladov (nie čistý tok).
-- Agregované cez celé obdobie 2014-2020 (fixný uzavretý program; per-rok = rozšírenie).

CREATE TABLE IF NOT EXISTS eu_flow_cell (
    payer_ico    VARCHAR NOT NULL,   -- prijímateľ (vlastník dokladu)
    payee_ico    VARCHAR NOT NULL,   -- dodávateľ
    payee_entity BIGINT,             -- rpo_id ak rozlíšený, inak NULL
    eur          DOUBLE  NOT NULL,   -- Σ celkova_vyska (hrubý objem)
    n_docs       INTEGER NOT NULL,
    provenance   VARCHAR NOT NULL DEFAULT 'observed',
    derived_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (payer_ico, payee_ico)
);

-- Pomenovaná medzera: doklady, ktoré NEMÔŽU vstúpiť do matice (chýba platiteľ,
-- príjemca alebo suma). Každý doklad práve v jednej kategórii → Σcely + Σexcl = Σdok.
CREATE TABLE IF NOT EXISTS eu_flow_excluded (
    reason     VARCHAR PRIMARY KEY, -- 'no_payer' | 'no_payee' | 'no_amount'
    n_docs     INTEGER NOT NULL,
    eur        DOUBLE,
    derived_at TIMESTAMP NOT NULL
);

-- E2.0: kolaps osi dodávateľa na ESA2010 sektor (výdavky EU-fondov podľa sektora
-- protistrany). 'unknown' = dodávateľ zatiaľ nie v RPO. Sektor + unknown = cely.
CREATE TABLE IF NOT EXISTS eu_flow_sector (
    sector     VARCHAR PRIMARY KEY, -- 'S.11'|'S.12'|'S.13'|'S.14'|'S.15'|'unknown'
    eur        DOUBLE  NOT NULL,
    n_cells    INTEGER NOT NULL,
    derived_at TIMESTAMP NOT NULL
);

-- E-col: stĺpcová identita na EU strane — obdoba §5b col osi (engine/flow.py).
-- Ročné EU príjmy dodávateľa (Σ celkova_vyska podľa roku datum_uhrady) vs jeho
-- vykázaný AVG-ročný obrat (recent_revenue/rev_years z entity_state_dependence,
-- D-055 bound). PER-ROK zámerne: E0 matica je hrubý objem cez celé obdobie, ale
-- porovnávať viacročný objem s jedným ročným obratom je scale chyba (D-055) —
-- rok proti avg-ročnému je časovo zhodná mierka, presne ako §5b.
-- POZOR na fidelitu: EU príjem = HRUBÝ objem dokladov (môže obsahovať DPH, interné
-- doklady, prekryv naprieč projektmi) → signál MÄKŠÍ než §5b observed. VIOLATION =
-- 'na kontrolu človekom' — kontext pre človeka, engine nerobí závery. Kľúč
-- (period_year, payee_ico) — nerozlíšený
-- dodávateľ dostane vlastný riadok, nezlieva sa do jedného NULL-entity vedra.
CREATE TABLE IF NOT EXISTS eu_flow_col (
    period_year  INTEGER NOT NULL,   -- rok z datum_uhrady
    payee_ico    VARCHAR NOT NULL,   -- dodávateľ (vždy prítomný v tejto osi)
    payee_entity BIGINT,             -- entity_id (== rpo_id) ak rozlíšený, inak NULL
    payee_label  VARCHAR,            -- canonical_name alebo IČO ako fallback
    eu_receipts  DOUBLE  NOT NULL,   -- Σ celkova_vyska pre (rok, dodávateľ) — hrubý objem
    n_docs       INTEGER NOT NULL,
    turnover     DOUBLE,             -- avg-ročný obrat (D-055); NULL = žiadny na zázname
    residual     DOUBLE,             -- turnover - eu_receipts
    status       VARCHAR NOT NULL,   -- 'ok' | 'VIOLATION' | 'no_control'
    note         VARCHAR NOT NULL,
    derived_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (period_year, payee_ico)
);

-- Pomenovaná medzera pre col os: doklady s dodávateľom+sumou ale BEZ dátumu sa
-- nedajú priradiť roku → nezahodia sa ticho. Σ eu_flow_col.eu_receipts + Σ no_year
-- = Σ celkova_vyska všetkých dokladov s dodávateľom+sumou (assert_eu_col_coverage).
CREATE TABLE IF NOT EXISTS eu_flow_col_excluded (
    reason     VARCHAR PRIMARY KEY, -- 'no_year'
    n_docs     INTEGER NOT NULL,
    eur        DOUBLE,
    derived_at TIMESTAMP NOT NULL
);
