# Aggregate write budgets

This describes the local aggregate admission implementation. It does not enable
aggregate mode or claim that the current DEV installation has accepted it.

`policy.write_slots` reserves a bounded number of distinct logical writes for
**each canonical run**, for the lifetime of that admission. It is not a concurrency
limit. `Ledger.reserve` allocates these effect identities before execution;
`prepare_write` consumes an unused identity. A successful settlement preserves its
terminal result and does not turn it back into an unused slot. Repeating the same
logical action uses its original identity rather than another slot.

Size this policy before pinning the source and admitting the run. Do not edit the
policy, replace an epoch, discard receipts, or create another root to bypass an
exhausted admission. Additional work needs an explicitly reviewed policy/lifecycle
decision; a timeout or missing reply does not replenish the budget.

For example, the sibling-refresh service scenario has these writes:

| Canonical run | Logical writes | Required slots |
| --- | --- | --- |
| Epic | Seed integration ref, merge A, refresh B, merge B | 4 |
| Child A | Create branch, candidate commit, open PR | 3 |
| Child B | Create branch, candidate commit, open PR | 3 |

With `write_slots: 4`, all three runs reserve four slots each: twelve slots in
every shared applicable domain, even though this scenario uses only ten. Existing
admissions and consumed writes in those domains must also fit their configured
`ceilings[domain].writes`. The test freezes a ceiling of sixteen before binding;
it never increases a limit in response to a denied write.

This example excludes C, CI-probe creation/closure, final publication, additional
candidate commits, CI fixes, Jira writes and target refreshes. Count those actions
in the corresponding canonical run before choosing a working policy. Token,
stage-job and active-worker ceilings remain separate constraints; satisfying the
write budget does not satisfy those constraints or establish a USD cost estimate.

The current policy accepts `write_slots` from 1 through 64. If a valid workflow
cannot fit that bound, stop at the admission boundary and design its lifecycle
explicitly. Do not recycle terminal identities or silently downgrade quality gates.

Implementation: `scripts/aggregate/ledger.py` (`reserve`, `prepare_write`,
`settle_write`), `scripts/aggregate/writes.py`, and
`tests/test_aggregate_refresh.py`. Native owner/key custody and live installed
acceptance remain separate release gates.
