-- eSK schema v0 — revenue mapping + state-dependence (DERIVED, not observed).
--
-- ruz_revenue_map: which (table_idx, position) in a report of a given template
-- holds NET TURNOVER. Derived from the official /api/sablona defs via
-- registeruz.revenue_cell (Čistý obrat, else Výnosy z hospodárskej činnosti spolu).
CREATE TABLE IF NOT EXISTS ruz_revenue_map (
    template_id      INTEGER PRIMARY KEY,
    income_table_idx INTEGER NOT NULL,
    revenue_position INTEGER NOT NULL,
    derived_at       TIMESTAMP NOT NULL,
    provenance       VARCHAR NOT NULL DEFAULT 'derived'
        CHECK (provenance = 'derived')
);

-- entity_state_dependence: how dependent a firm is on the state, TEMPORALLY ALIGNED.
-- HEADLINE = dep_recent = trusted state contracts SIGNED in the years we have net
-- turnover for  /  net turnover summed over those same years. Aligning periods is
-- what stops a 2017 contract peak being divided by 2024 near-zero turnover
-- (the Bellafino/GUARANT case, 2026-07-13). lifetime_state is kept for context;
-- firms with low recent turnover but a large lifetime are 'flag' (review: live
-- shell, dormant-with-history, ER artifact, or amount error) — a data pattern to examine.
CREATE TABLE IF NOT EXISTS entity_state_dependence (
    entity_id       BIGINT PRIMARY KEY,
    canonical_name  VARCHAR,
    rev_years       INTEGER,   -- # of statement years in the aligned window
    recent_revenue  DOUBLE,    -- Σ net turnover over those years
    recent_state    DOUBLE,    -- Σ trusted state contracts signed in those years
    lifetime_state  DOUBLE,    -- Σ trusted state contracts, all years (context)
    dep_recent      DOUBLE,    -- HEADLINE: recent_state / recent_revenue
    bucket          VARCHAR,   -- 'ranked' | 'flag' | 'below_floor'
    derived_at      TIMESTAMP NOT NULL,
    provenance      VARCHAR NOT NULL DEFAULT 'derived'
        CHECK (provenance = 'derived')
);
