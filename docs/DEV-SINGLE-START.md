# One manual start — DEV acceptance

## Automatic recovery update — 30 November 2026

[Automatic recovery](DEV-AUTOMATIC-RECOVERY.md) is now installed and live-verified:
one start survived three controller process crashes and local cache losses, then
reached green PR21 with five sessions, one commit and one PR. Main/MCP controllers
are v28/v7; control v3. All 22 DEV automations remain paused. Physical executor
loss is contract-tested only. Earlier limitations and PR357-open observations
below describe the preceding acceptance snapshot. Final audit observed PR357
merged externally by serhii-nochevnyi at 18:09 Kyiv; this task did not merge it.


One manual `start` completed the installed delivery pipeline in 416.374 seconds
(6 min 56 sec), with no external tick/resume/finalize or local controller.
[Service PR20](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/20)
is open, reviewed and unmerged; its exact-head `quality` CI passed
([run](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46447576081)).

## What runs remotely

`ticket/start` admits a text snapshot; `ticket/start-jira` reads the mapped Jira
issue. Both share the bounded loop in `manual_delivery.py` with the exact-snapshot
MCP pilot's `mcp-pilot/start`. The installed controller performs planning, independent
plan review, implementation, publishing, validation, independent content review,
PR creation and CI observation/normal bounded repairs. It checkpoints each step and
emits stage-change progress. Scope, model policy, budgets and review gates remain
those of the admitted profile. A paused/terminal admission does not dispatch again.
Failure or a block returns a structured reason and nonzero exit, not green delivery.
No merge action is introduced.

## Live proof

Native run `run_1b195a9206414904804e334c5de35c94`, controller v25, root
`7168d9b0-e8e8-460f-b5e9-2bf991bef198`, source
`be262ab28f148b2537f1aad188347af51cfef963`:

- Exactly one person/manual controller start and one attempt; only GET observation
  afterwards. All nine recorded delivery stages belong to this same run/root.
- Five separate accepted role sessions, all idle at completion. Validation and
  review pass on head `2d9a5fc131b6ad17ed8859ac68595f5b663837f1`.
- Only `tests/test_single_start_service.py` changed (15 added lines). No Jira write,
  product task, deliberate fault injection, merge, deployment or effort campaign.
- Result `ready_for_acceptance`, CI green, delivered false. Observed accounting
  468,557 tokens, including cached input; not a monetary cost estimate.
- Both main refs unchanged. PDF-16315 PR357 remains open at
  `a2d9b85e0082726880dc2eb34eff297682054f78`, unmerged and untouched.
- All 17 original-project and 3 MCP-project automations remain paused.

Machine evidence: `reports/dev-single-start-verification.json`; native output and
observer/submit receipts under `.local/single-start/`. `observe.py` performs GETs
only and contains no advance/tick/start mutation.

## Installed final build and use

After live acceptance, source `8534de8b5a9e1f9cbf8b29025f5602ecc69cc09f` added
only structured nonzero outcomes for blocked/failed start and operator documentation.
The shared drive loop is unchanged. That adjustment passed the targeted failure
check and full source CI. Final installed main controller v26 and MCP controller v5
were checked byte-for-byte; both retain 4200-second attempt limits and paused status.
Details: `reports/dev-single-start-installed.json`.

See [operator commands](DEV-MANUAL-OPERATOR.md). `prepare` retains admission-only
behavior. Ticket `start --profile working` runs delivery. Epic/investigate start
retain their prior intake semantics in this iteration. The MCP start still admits
only its approved exact ticket snapshot; this is not yet generic repository onboarding.

The queued-control limitation observed below in the initial version is resolved
by [independent live controls](DEV-LIVE-CONTROL.md) in controller v27 / MCP v6.
The historical initial-version boundary follows for traceability.

This is one bounded long native run, not event-based continuation. The existing
3600-second delivery deadline and budgets still apply. The automation's platform
queue serializes runs: status/cancel/drain sent to that same automation wait behind
the start. Observe native progress while it is running. Independent out-of-band
controls and automatic continuation across a killed native attempt remain later work;
no such behavior is claimed by this basic acceptance.
