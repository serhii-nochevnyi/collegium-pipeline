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

### Existing session before its first prompt (2026-12-05)

A verified existing session can carry `prompt_not_started` only after a complete
empty user-message history and either no original prompt effect attempt or the
write-ahead hook's positive no-call record. Empty history after an uncertain
prompt submission still blocks reconciliation. This marker permits the normal
manual dispatcher to resume the same session and original prompt idempotency
key; it neither creates a replacement nor claims a completed worker turn.
The signed-source/SDK fixture performs that handoff, one prompt submission and
two repeated resumes with unchanged session/turn IDs. Native deployment remains
unverified; these are local platform-shaped protocol fixtures.

### Typed repository-target receipts (2026-12-05)

Pending legacy repository-target and probe-close reads now keep the transport
reconstructed by their original typed action, including its frozen capability
and `target_repo_scope.json` check. Only that temporary transport's journal
reference moves from the committed prefix to the observed local tail. The
original helper, request, historical code and receipt checks remain in force.
Local fixtures issue the helper grant from the actual package before admission,
then verify pending target/probe recovery twice with no extra helper POST,
provider mutation or journal change.

### Failed prompt checkpoint in a warm local tail

Warm comparison gathers original worker observations for prompt effect records
after the native head. It admits only an adjacent attempt/no-call pair for the
original native pending intent, and only with the verified unsent-prompt result.
No synthetic launch is stored. The fixture cuts the actual prompt checkpoint
after allowing preceding SDK metadata ticks, verifies custody twice without
journal writes, then resumes the same session and key once.
