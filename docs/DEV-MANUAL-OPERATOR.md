# Manual DEV operator

## Automatic recovery update — 30 November 2026

[Automatic recovery](DEV-AUTOMATIC-RECOVERY.md) is now installed and live-verified:
one start survived three controller process crashes and local cache losses, then
reached green PR21 with five sessions, one commit and one PR. Main/MCP controllers
are v28/v7; control v3. All 22 DEV automations remain paused. Physical executor
loss is contract-tested only. Earlier limitations and PR357-open observations
below describe the preceding acceptance snapshot. Final audit observed PR357
merged externally by serhii-nochevnyi at 18:09 Kyiv; this task did not merge it.


The installed bundle owns execution and its signed state. The remote client only
submits canonical events and observes the original native run; it never runs a
local controller. DEV credentials come from the existing `lap login` environment.
No secret values are command arguments. Automation schedules must remain paused.

From the repository, prepare a JSON snapshot file. A ticket has `source: "text"`,
`source_id`, `repository`, `title`, and `requirements`. An epic uses `epic/v1`;
an investigation uses its documented immutable intake. Each command needs a NEW
receipt filename; observe reuses that receipt and never repeats the POST.

```sh
uv run --locked python -m collegium_pipeline.operator start --lane ticket --profile working \
  --input /absolute/path/task.json --receipt .local/task-start.json --wait 45
uv run --locked python -m collegium_pipeline.operator status --lane ticket \
  --run-id ROOT --receipt .local/task-status.json --wait 45
uv run --locked python -m collegium_pipeline.operator pause --lane ticket \
  --run-id ROOT --receipt .local/task-pause.json --wait 45
uv run --locked python -m collegium_pipeline.operator resume --lane ticket \
  --run-id ROOT --receipt .local/task-resume.json --wait 45
uv run --locked python -m collegium_pipeline.operator observe \
  --receipt .local/task-resume.json --wait 45
```

For `--lane ticket`, `start` admits the immutable task and drives planning,
independent plan review, implementation, validation, independent content review,
PR creation and exact-head CI inside one installed DEV run. `start --jira KEY`
reads the mapped Jira issue and follows the same loop. Use `--profile working` for
the ordinary configured repository. Existing model, path, review, repair and token
limits apply. No merge occurs. Native progress is `COLLEGIUM_DELIVERY_PROGRESS`;
observe the original start receipt until `ready_for_acceptance` or a stop reason.
Each observe stores the latest valid marker's `run_id`, `state`, `head`, `cycle` and
PR `number`/`url` as a separate `progress` object in that same receipt.
The local observer only reads; it never supplies a tick or resumes a schedule.

`prepare` (with the same input/Jira flags) preserves admission-only behavior without
workers. `resume` unpauses an admission without running a full new start. Epic and
investigate `start` retain their existing intake-only behavior in this iteration.
The separate MCP controller supports `{action: "mcp-pilot", operation: "start",
task: ...}` under its existing exact snapshot policy; it cannot select another task.

The controller attempt limit is 4200 seconds, covering the existing 3600-second
delivery deadline plus checkpoint time. A start is one long native run. While the
ticket controller is busy, this client routes `status`, `cancel` and `drain` to the
separate paused `pipeline-live-control-v1` automation. They do not enter the long
start's queue. Idle/legacy controls retain their original controller route.

Status includes snapshot time/age, the original native run's status and independently
observed worker turn states. Cancellation/draining acknowledges a durable request;
`request_applied` distinguishes it from application. The controller checks the
mailbox before another delivery step, interrupts only its confirmed owned turn for
cancel, or drains without accepting results/new stages. An already in-flight step
may finish before the request is observed. Claims release only after actual settlement.
See [live acceptance and measured latencies](DEV-LIVE-CONTROL.md).

For a long MCP start, invoke `pipeline-mcp-live-control-v1` in its DEV project with
`{action: "delivery-control", operation: "status" | "cancel" | "drain", run_id: ROOT}`.
Both controls are repository/MCP-free and verify person/manual origin and owner.
All schedules stay paused; flags stay disabled in installed task settings.

## Compact summaries

Every operator command accepts an optional `--summary` flag:

```sh
uv run --locked python -m collegium_pipeline.operator observe \
  --receipt .local/task-start.json --summary
```

The flag is view-only. It changes just the JSON printed to the terminal. The receipt
file stays the complete record (task, acknowledgment, result), default output is the
full record, and the exit status is computed from the full record. No request is made.
The summary lists `automation_id`, `remote_run`, `status`, the result's `run_id`,
`state`, `head`, `base`, `cycle`, `tokens` and `reason`, PR `number`/`url`, CI
`state`/`head`/`external_actions`, and for `validation` and `review` the `verdict`,
`revision`, `session_id` and `current`. Task, event, acknowledgment, error and raw
worker/CI payloads are omitted. A queued record or one without a result shows null
fields and null quality stages.

`--summary` also shows `progress` (null when none was observed). It is advisory only: a
way to find the root and phase while the native run is active, not a result, quality
receipt, CI verdict, acceptance or execution authority. It never fills result, quality
or `current` fields, and malformed markers are ignored. Repeat `observe` on the same
receipt rather than submitting another start; observing only reads.

`current` is true only when the result's nonempty `head`, `base` and
`admission_config_digest` equal the evidence revision's `head`, `base` and
`config_digest`; otherwise it is false. It is independent of the verdict. It only
reports revision matching in the stored record: it is not acceptance, not a fresh
GitHub gate and does not bypass any quality gate.

## Working-artifacts ticket profile

The [working-artifacts profile](DEV-WORKING-ARTIFACTS.md) is a ticket-only DEV profile
for new tasks in this pipeline's own repository. Start it once, then observe the SAME
receipt:

```sh
uv run --locked python -m collegium_pipeline.operator start --lane ticket \
  --profile working-artifacts \
  --config .github/lap/collegium-pipeline-dev/controller/working-artifacts-settings.json \
  --input /absolute/path/task.json --receipt .local/working-artifacts-start.json \
  --summary --wait 45
uv run --locked python -m collegium_pipeline.operator observe \
  --receipt .local/working-artifacts-start.json --summary --wait 45
```

`--config` pins the expected installed settings; the client refuses the start if they
differ from the installed controller's working-artifacts settings. `--wait` bounds only
client observation (at most 45 s), not the native run. If observation returns while the
run is still queued, running or waiting, observe the same receipt again; do not submit a
second start because observation returned. If acknowledgment is unknown, reconcile the
original receipt rather than submitting a replacement.

The installed coordinator owns candidate artifact transfer and the normal independent
validation, independent review, PR creation and exact-head PR CI. The operator does not
import candidates, repair or resume stepwise. The profile covers regular UTF-8
additions/edits only; tasks needing deletions, or renames that require deletion, must
use `--profile working-quality`. Schedules remain paused and no merge occurs.

## Read-only readiness and evidence

Use the standard client to check the installed working lane and its Jira/epic
mapping without admitting a task or launching a model:

```sh
uv run --locked python -m collegium_pipeline.operator preflight --lane ticket \
  --profile working --receipt .local/working-preflight.json --wait 45
uv run --locked python -m collegium_pipeline.operator preflight --lane epic \
  --profile working --receipt .local/epic-preflight.json --wait 45
uv run --locked python -m collegium_pipeline.operator preflight --lane investigate \
  --receipt .local/investigate-preflight.json --wait 45
uv run --locked python -m collegium_pipeline.operator mcp-preflight --lane investigate \
  --receipt .local/mcp-preflight.json --wait 45
```

Ticket preflight requires the explicitly selected working profile. Epic preflight
reads the configured Jira cloud and broker scope. Investigation preflight checks
its pinned workers/read-only repository; MCP preflight checks the controller's
exact DEV/SHARED grants and authenticated tool schemas. These are manually invoked
paused scripts, with no paid agent, tracker write or execution activation.

An existing investigation status returns evidence_catalog and evidence_fresh.
Use one of its admitted source IDs to inspect that captured evidence:

```sh
uv run --locked python -m collegium_pipeline.operator evidence --lane investigate \
  --run-id ROOT --source-id SOURCE_ID \
  --receipt .local/investigate-evidence.json --wait 45
```

This verifies/reads the stored source; it does not query the backend again, refresh
an expired observation or approve the proposal. The native response omits the raw
backend response; captured excerpts and private metadata remain in ignored receipts.

Ticket status now includes head/base, branch, PR, repair cycle, tokens, compact
validation/review and the last observed CI for that head. evidence_is_snapshot is
true: reading status does not replace a fresh GitHub gate at acceptance. Raw
worker payloads/logs are not returned. A succeeded native process without a parsed
structured result, truncated output or invalid Jira preview returns nonzero from
the operator rather than a successful verification.

Jira can be read before admission:

```sh
uv run --locked python -m collegium_pipeline.operator preview --lane epic \
  --jira EPIC-KEY --receipt .local/jira-preview.json --wait 45
```

Use lane `ticket` for an ordinary issue. Preview reads getJiraIssue and paginated
children for an epic, verifies identity, parent, type, directed dependencies and
path ceilings, and returns a snapshot without admission or agents. `start --jira`
is an explicit admission and should be used only after the owner chooses work.
Do not use the old prototype top-level `action: prepare` for cloud task intake;
the durable canonical form is `action: ticket, operation: prepare`.

Equivalent console Run-now data:

```json
{"action":"ticket","operation":"status","run_id":"ROOT"}
```

Replace `ticket` with `epic` or `investigate`. Start uses `operation: prepare`
and a `task`, `graph` or `intake` object respectively. Pause/resume use `run_id`.
Invoking Run now on a paused automation leaves its schedules paused. Never use
`lap automations resume` to resume a pipeline task.

DEV Jira mapping uses the same shared Atlassian site previously verified by
metadata: Epic type10000, Blocks10000 inward, Depends10400 outward. A child with
an external prerequisite refuses admission until replanned. Jira is SHARED;
DEV agent/runtime/control credentials and AK DEV evidence stay separate. No Jira
write tools are granted to controllers or workers.

Receipts include the immutable input and may contain private Jira content. Keep
them in ignored `.local`, do not publish raw previews. If submission acknowledgment
is unknown, inspect/reconcile the original request; do not submit a replacement.

Preview responses include `valid`. Missing requirements or an empty epic return a
structured validation code and issue identity, with `admitted: false`. Valid
responses include snapshot/acceptance digests and compact identities/dependencies;
full private requirements are not exported to the operator output. Source data
must meet the same strict checks before an actual start. A native run can succeed
in reading an invalid snapshot; the operator exits nonzero for `valid: false`.

Working scope is now installed separately: use --profile working for ticket/epic
start, status, pause, resume and preview. The same flag is required on each
operation for that admission; omit it for the preserved service profiles.
See [working profile and GitHub broker](DEV-WORKING-PROFILE.md). Execution stays
disabled and schedules paused until explicitly activated; no pilot was selected.

## Confirm a reviewed decision and hand it to delivery

Use decision-preview and approve-decision in the investigate lane, then handoff
in the epic lane with --profile working. The input to handoff can be the succeeded
approval receipt itself. Confirmation requires exact proposal/graph/target-policy
digests and the server-authenticated person/manual origin. It creates a durable
application decision; platform Inbox/access approvals keep their native boundary.

[Complete commands and verified service IDs](DEV-DECISION-HANDOFF.md).
The imported graph starts queued/paused, without paid execution, Jira export or
schedule activation. Repeat confirmations/imports retain the same receipt/root IDs.

## Permanent manual shutdown (ticket and epic)

```sh
uv run --locked python -m collegium_pipeline.operator cancel --lane ticket \
  --profile working --run-id ROOT --receipt .local/task-cancel.json --wait 45
uv run --locked python -m collegium_pipeline.operator drain --lane epic \
  --profile working --run-id ROOT --receipt .local/epic-drain.json --wait 45
```

Both commands close admission permanently, including every child of an epic.
`cancel` asks confirmed current owned turns to interrupt; `drain` lets current turns
finish. Neither starts further stages or accepts late results. Existing PRs and commits
remain available for review. Schedules remain paused.

While work/effects remain unresolved the state is `cancelling` or `draining`, with
capacity retained. Repeat the same command with a NEW receipt to observe settlement;
use `observe` on the original receipt to recover its acknowledgement. Status is a stored
snapshot, not an automatic poll. Terminal states are `cancelled`/`drained`; resume is
refused, and a subsequent drain cannot downgrade cancel. Explicit new work needs a new
admission identity. Both operations require a person/manual native run.
