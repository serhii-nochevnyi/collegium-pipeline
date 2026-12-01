# DEV sync recovery and normal epic acceptance

Scope: resolve the existing DEV sync500, apply the prepared bundle, complete the
original service epic A/B→C. Preserve paused schedules, existing private worker
bindings, historical runs and main. No effort/fault campaign or product pilot.

Root cause recovery: DEV logs show SQL25P02. Two prepared, unused script helpers
have the exact names the new bundle wants to create but were not yet claimed.
Rehearsal catches a duplicate-name refusal and continues its aborted transaction.
Temporarily move only those two unowned helper names, plan, restore original names
in finally, then claim their original IDs in the real installation plan. No new
helpers, code rewrites, credential changes or launches. This removed sync500.

Apply reviewed exact plan cc30bfef2d6b7c90baad427926bc4473ab8fb7375e25dfd82e94f5118d228a6c
at76f6070. Compare all installed code bytes and original helper pins. Manually run
installed epic, observing original remote identities; merge accepted A/B fixtures
only into the isolated service base via signed App broker, then allow C. Finish
integration validation, independent review and actual CI. Keep main untouched.

Observed normal-path blocker: the configured unittest argv uses system Python,
while Ruff exists only in the project's locked dev dependencies. A/B validation
correctly failed; automatic code fixers could not repair an environment-only issue
(one failed, the other returned unchanged fixture text, rejected without a commit).
The manual supervisor is stopped and all paid turns are terminal/retained.

Maintenance: validation checkout prepares uv.lock via uv sync --locked and executes
the same configured argv with .venv/bin on PATH. A guarded service retry restores
only the original A/B candidate evidence at their unchanged heads, after matching
the accepted missing-Ruff failures and settled work. It retains the original roots,
plans, packets, usage, branches and commits; C remains dependent on both merges.
No quality verdict is changed and no new fixture/PR is created by correction itself.
Two focused regressions and the relevant delivery/epic/bundle/recovery tests pass.

Acceptance complete: original root3aff1952-d495-4196-b31a-b25a4be9c906 is
ready_for_acceptance, all three fixture PRs merged into the isolated service base,
final headb7593e6e05cf9699d5c261156ff82dcc07466dfb has accepted integration
validation, independent review and green CI46287673892. Final read-only receipts
verify actual A/B overlap, dependent C, exactly3 candidate commits/PRs and21unique
completed native jobs. Main and paused/private environment boundaries preserved.
