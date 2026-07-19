-- eSK schema v0 — CRZ amount data-quality flags (DERIVED, not observed).
--
-- Register-faithful: crz_contract is NEVER mutated. This table records a DERIVED
-- judgment on whether a contract's stated amount is plausible, so value-weighted
-- queries can filter to trustworthy rows (flag = 'ok'). A flag is a data-quality
-- signal for review, NEVER a statement about the contract or its
-- parties (project rule: signals are review items, never conclusions).
--
-- Thresholds are sourced and documented in engine/amount_gate.py.
CREATE TABLE IF NOT EXISTS crz_amount_flag (
    crz_id       BIGINT PRIMARY KEY,
    amount_total DOUBLE,                 -- the value judged (copied for convenience)
    flag         VARCHAR NOT NULL,       -- 'ok' | 'review' | 'implausible'
    reason       VARCHAR NOT NULL,       -- within_bounds | exceeds_single_contract_ceiling
                                         --  | gray_zone_megaproject | field_divergence
    derived_at   TIMESTAMP NOT NULL,
    provenance   VARCHAR NOT NULL DEFAULT 'derived'
        CHECK (provenance = 'derived')
);
