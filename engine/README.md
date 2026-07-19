# engine/ — consistency gate + balancing estimator
The Critic. (1) The GATE: reject any state where flows don't reconcile / balances
don't sum to zero. Adapt the pattern from ../AGORA/consistency/checks.py. (2) The
ESTIMATOR: given partial cells + row/column totals + adding-up constraints, solve
for the consistent full matrix (matrix balancing / RAS / entropy). Filled cells are
tagged balance-estimated — never presented as observed.
