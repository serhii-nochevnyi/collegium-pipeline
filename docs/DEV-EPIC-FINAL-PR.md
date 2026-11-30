# DEV final epic PR — verified 2026-11-30

The installed bundle v21 published [final service PR19](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/19)
after the accepted A/B→C integration and recorded ready_for_acceptance on its own
[green pull_request CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46413333452).
The final PR is open, non-draft and unmerged; delivered remains false.

| Evidence | Result |
|---|---|
| Epic root | 8049688e-6092-4335-89fa-b9caa657d3ad |
| Accepted child PRs | A17 / B16 / C18, merged in the original isolated integration ref |
| Exact integrated/final head | 008aa0061aa01cd3595001b55c8542571ad108f1 |
| Final run-owned branch | collegium/8049688e-6092-4335-89fa-b9caa657d3ad |
| Isolated acceptance target | collegium/2a4a5d10-17ca-4171-ae2d-2a54b7c49d52 |
| Target revision | e4c99f2604c6eb2d10a53b90d841b80d952ec77f |
| Final diff | Only tests/test_epic_service_a.py, _b.py, _c.py |
| Final CI | run46413333452 / job141829615754 / suite125538334016, success; 381 tests/Ruff |
| Controller source CI | run46412585581, success; 399 tests/Ruff |
| Installed runtime source | 18c0902193a20b43133ccb33e72b1cfb96e811e8 |

The native waiting-stage run run_7678bacc34034a5585ac3d76f36a0379 published the
single PR and returned waiting_final_pr_ci despite an older green integration
check on the same SHA. Re-entry run_e1807161254047fd83cdd67c8418b1b8 retained the
same PR/node/head/branch and recorded green/ready_for_acceptance. Independent
GitHub reads confirmed one PR for the branch, exactly three allowed files,
mergeability and unchanged main dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451.

## Publication and quality gates

An installed policy separates the integration ref from the final target. The
finalizer rechecks actual child merges/containment, accepted independent combined
validation/review, target ancestry, exact allowed diff and stable refs. It forks
the final branch at the accepted head; no new candidate commit or paid worker
stage is needed. Durable branch/PR intents and observations reuse the original
identities. A final PR's own pull_request workflow/check suite and exact head must
be green, followed by fresh head/base/ref/mergeability checks.

The configured scheduler follows integration with this stage. Manual
final-pr --lane epic --profile working --run-id ROOT invokes the same finalizer;
the installed fixed working service uses mode final-pr. This installed policy is
scoped to this accepted service root/head and isolated target. A product's target,
integration-ref policy and activation are separate explicit configuration.

A new paused App adapter aut_21f4a23d25184e98b68b26a1c036385a is claimed by the
bundle. It permits only the fixed final/acceptance refs and PR and has no commit,
merge or main-write operation. Ordinary working and service merge broker pins are
unchanged. Exact install plan SHA:
a629e64f3ec543543f21f3c58a68672a6e591a4ca93782472313da874a0e5439.

Whole-archive bounded zlib compression preserves the exact deterministic ZIP
module bytes, integrity/member checks and zipimport while keeping code.files
below the unchanged256000 limit. Historical ZIP encoding remains readable.

## Retained work and limits

The original18 worker sessions and1,950,673-token accounting are unchanged.
Existing child commit receipts remain3; PR receipts become4 including finalPR19.
No new model turn, effort test, pilot, Jira mutation or main merge occurred.
All14 DEV and27 PROD automations remain paused, with18 private worker bindings
per environment unchanged and PROD runtime bytes untouched. Eleven managed DEV
code sets match the installed bundle.

A control-plane connection outage interrupted source publication before its
mutation; the recorded not_started action was resumed after access returned.
An initial read job and an extra post-acceptance diagnostic replay failed with
executor_lost. The extra diagnostic replay is **not** counted as a successful
repeat; its receipt is retained. It created no duplicate PR and does not replace
the successful waiting→green native evidence above. No fault campaign or paid
stage was replayed to hide those failures.

Machine proof: reports/dev-epic-final-pr-verification.json. Raw private receipts
use .local/dev-epic-final-*; the original A/B→C evidence remains unchanged.
Full-spec readiness is still false: product rollout/target policies, cancel/drain,
distributed database/webhook semantics and operational configuration remain work.
