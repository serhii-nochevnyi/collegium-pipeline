# Manual DEV operator

The installed bundle owns execution and its signed state. The remote client only
submits canonical events and observes the original native run; it never runs a
local controller. DEV credentials come from the existing `lap login` environment.
No secret values are command arguments. Automation schedules must remain paused.

From the repository, prepare a JSON snapshot file. A ticket has `source: "text"`,
`source_id`, `repository`, `title`, and `requirements`. An epic uses `epic/v1`;
an investigation uses its documented immutable intake. Each command needs a NEW
receipt filename; observe reuses that receipt and never repeats the POST.

```sh
uv run --locked python -m collegium_pipeline.operator start --lane ticket \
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

Use `--lane epic` or `--lane investigate` with the same commands. `start` admits
an immutable snapshot and persists it, without dispatching workers. `resume`
unpauses that admission; it does not resume an automation schedule or grant
execution/write permission. Paid execution remains a separate explicit native
`tick`/delivery action behind installed policy gates. This release leaves those
gates disabled outside the previously authorized service fixtures.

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
