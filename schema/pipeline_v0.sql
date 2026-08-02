-- eSK schema v0 — pipeline run ledger (DERIVED bookkeeping, not register data).
--
-- The twin must be able to state its OWN freshness: which day's registers it
-- reflects, when it last refreshed, and whether the last refresh succeeded.
-- Without this a public demo can silently show stale data, which costs more
-- credibility than a visible gap.
CREATE TABLE IF NOT EXISTS pipeline_run (
    run_id      BIGINT NOT NULL,          -- epoch seconds when the run started
    step        VARCHAR NOT NULL,         -- 'crz_incremental' | 'resolve' | 'amount_gate' | 'dependence'
    started_at  TIMESTAMP NOT NULL,
    finished_at TIMESTAMP,
    status      VARCHAR NOT NULL,         -- 'ok' | 'failed' | 'skipped'
    rows        BIGINT,                   -- rows/records affected, where meaningful
    detail      VARCHAR
);
