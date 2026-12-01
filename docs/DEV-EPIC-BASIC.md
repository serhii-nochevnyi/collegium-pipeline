# DEV epic A/B → C — verified

2026-11-29. Original service root `3aff1952-d495-4196-b31a-b25a4be9c906` reached
`ready_for_acceptance`, `delivered=false`, entirely from the installed Collegium
DEV bundle (controller v6). Local scripts submitted/observed native runs and
signed service-only App merges; no local delivery engine or model execution.

| Child | PR | Accepted head | Result |
|---|---|---|---|
| A | [PR#12](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/12) | `f34bd7c7d5f1818f3461893dadf65bdd21fe270a` | Merged into isolated base after green CI |
| B | [PR#11](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/11) | `88bfaccdd1d5d49bb89c30644c89a8d6d0483541` | Merged into isolated base after green CI |
| C | [PR#13](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/13) | `56f5dcc73e982380b4e15bffa89466fa8f2106b3` | Merged into isolated base after green CI |

A/B planning actually overlapped. Both children passed validation and independent
review, then exact-head CI before their signed merges into the isolated service
base. C started only after both remote merge runs finished, using their combined
base. Its accepted result was merged into that same isolated branch. Final
integration validation, independent review and [exact-head CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46287673892/job/141423920007) passed at
`b7593e6e05cf9699d5c261156ff82dcc07466dfb`. All three fixture bytes match the admitted revision.

The run retains exactly three candidate commit receipts and three child PR receipts,
21 distinct native worker jobs and 2,635,661 observed tokens.
Historical failed environment checks/fixer outcomes remain accounted in that total;
they are not rewritten as passes. Main stays at
`dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451`. The service probe PR10 was closed without merging
to main after acceptance. These child merges are acceptance fixtures, not a product pilot.

## Corrections made on the actual basic path

DEV installation sync500 was isolated to duplicate names of two prepared,
unclaimed script helpers. The original IDs were adopted using explicit installation
claims after a reversible name isolation. Normal sync now succeeds. The platform's
rehearsal transaction bug remains documented in [sync recovery](DEV-SYNC-RECOVERY.md);
no platform deployment, database edit or controller override was performed.

First A/B validation correctly failed because system Python lacked declared Ruff
dependencies. Checkout now runs `uv sync --locked` and puts `.venv/bin` on PATH,
retaining the configured validation argv. A guarded one-shot service correction
revalidated the same root, children and commits after settled fixer outcomes.
No extra candidate commit or PR was created by that correction. The corrected
native receipt records locked dependency setup and the original argv exiting 0.

Source/runtime change `8649ff54eb04daaef4510b3e09e3db1bfea088c3` passed
[source CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46284953170)
with 367 tests and Ruff. The shown installation plan
`4e8350bab054bb3d5f3c76ce9086ea44f62ee196be867fbce33eeab0c7bf2dc4`
was applied; all seven managed automation code bodies match the DEV bundle.

All 10 DEV and 27 PROD automations remain paused. Eighteen private worker bindings
in each environment are unchanged; all installed PROD runtime bytes still match
the previous bundle (controller33/investigate12). No effort or fault campaign,
pilot selection, Jira writes or main merge was performed.

Machine evidence: `reports/dev-epic-basic-verification.json`; private original
run/checkpoint/merge receipts remain under `.local/dev-epic-basic-*`. The separate
DEV authenticated MCP acceptance is still pending and is not inferred from this
GitHub-only epic result.
