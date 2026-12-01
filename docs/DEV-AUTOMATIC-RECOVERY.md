# DEV: automatic recovery of a long manual start

Verified 30 November 2026 from the installed bundle, without a local controller.
One API start reached an open green PR after three controller-child SIGKILLs,
each followed by removal of local SQLite and artifact cache. The local client
submitted once and only observed progress; it sent no tick, resume or retry.

## Behavior

The installed supervisor restarts a child after a temporary failure or unexpected
process termination, at most three times within the existing delivery deadline.
A signed restart witness and server-verified native identity admit recovery.
The controller restores its independent checkpoint and reconciles existing
sessions, commit and PR outcomes before continuing. Conflicting or uncertain
outcomes block delivery rather than being blindly replayed. Policy failures,
successful cancel/drain and intentional native cancellation do not trigger retry.
Independent status/cancel/drain remain available through the control automation.

A whole executor loss is a separate platform mechanism: the supported second
native attempt must follow an executor_lost first attempt. This identity and
restore path is contract-tested; physical executor loss was not exercised live.
No general retry after exhausted native attempts is claimed.

## Live acceptance

- Installed main controller v28, MCP controller v7, both control agents v3.
- Runtime source: 16709cd34fd435567494d1338e42acd3b9947204.
- Source CI: [46464988363](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46464988363), 417 tests and Ruff passed.
- Native run: run_a6b6dde5f311469399d0f3922c6dd0a4; one attempt, 504.453 seconds.
- Fault points: worker launch, successful commit reply, successful PR reply,
  before their corresponding local acknowledgement. All three independent
  restores reported zero external mutations.
- Five distinct role sessions; the original planner session was reused.
- Exactly one commit and one PR for the run branch, including all-state PR lookup.
- [PR21](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/21) remains open, unmerged.
- Exact head c259fc600fae0a57f1f9b20deefb0b16c76046aa passed independent
  validation, code review and [CI46466960924](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46466960924).
- Result ready_for_acceptance; no merge, Jira writes or effort campaign.
- All 18 main-project and four MCP-project automations remain paused.

Machine-readable evidence: reports/dev-automatic-recovery-verification.json.
Both installations and immutable task configuration were separately audited.
The signed crash fixture is limited to the fixed expiring DEV service task;
it is not a normal task input or a user-selectable crash flag.

## External PR357 observation

This task performed no merge. During final audit GitHub reported PR357 merged
by serhii-nochevnyi at 2026-11-30 16:09:08 UTC (18:09 Kyiv), merge commit
c1c0e58445186aaa6e8e40ce714040fc8125ca41. Its head was unchanged.
The earlier reports describing PR357 as open are historical snapshots.
The personal pipeline repository main remained unchanged.
