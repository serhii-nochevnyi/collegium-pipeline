# Native epic operator notes

Operator notes for running `--profile epic-native` by hand on DEV
(`epic-delivery/v2`, `signed_integration` child merges,
`config/dev/epic-native.json`). The full contract lives in
[DEV-EPIC-PROFILE.md](DEV-EPIC-PROFILE.md) and
[DEV-MANUAL-OPERATOR.md](DEV-MANUAL-OPERATOR.md); it is not repeated here.

## All automations stay paused

Every DEV automation stays paused: the main controller, the independent control
automation, and the child, integration and final-publication brokers. A person
starts each execution by hand. Schedules are never resumed, and the local client
never runs a controller or supplies ticks. Credentials come from the existing
login environment and never appear as command arguments.

## One manual start

```sh
uv run --locked python -m collegium_pipeline.operator start \
  --lane epic --profile epic-native \
  --input /absolute/path/graph.json --receipt .local/epic-native-start.json --wait 45
```

Use an `epic/v1` graph with strategy `integration_branch`, or `--jira KEY`
instead of `--input`. Use a new receipt for every command. Follow progress with
`observe --receipt` on the original start receipt, never a second POST. One
start drives the whole graph inside one long native run with a durable deadline.
`resume` only re-observes the same root, and `prepare` stays admission-only.

## Status, cancel and drain while running

```sh
uv run --locked python -m collegium_pipeline.operator status \
  --lane epic --profile epic-native --run-id ROOT --receipt .local/status.json
```

`cancel` and `drain` take the same flags. While a start is running, these go to
the separate paused control automation bound in `config/dev/control-planes.json`,
not into the start's queue; without that binding they are refused. Cancel and
drain settle through the shutdown path and release ownership of the integration
ref.

## Parallel tasks, then verified dependencies

Independent graph nodes run in parallel, each with its own planning, review,
validation and CI. Ready children integrate one at a time into the owned
`collegium-integration/<uuid>` branch. A dependant starts only after each
dependency has a verified merge receipt contained in the actual integration
ancestry. A ready PR alone never releases dependent work.

## Graph-owned refresh and quality

A stale sibling refreshes only its own graph-owned child branch, keeping the
accepted candidate bytes and file modes. Validation, independent review and CI
repeat on the new revision without using a code-repair attempt. After combined
integration, independent combined quality review and frozen-base scope checks
run. Integration never pushes or merges to `main`.

## Draft CI probe and final PR

After the first child integration, a graph-owned draft CI probe PR opens. Only
that probe's own current-head workflow suites from the pinned provider count as
combined CI. The final PR needs its own current-head green CI. The controller
closes only its exact unmerged probe. The start returns `ready_for_acceptance`
only when the final PR CI is green and the probe closure is durable. The final
PR stays open and unmerged, awaiting the owner's merge; nothing in this lane
merges it.

## Not the historical epic-execution lane

`--profile epic-execution` (`config/dev/epic-execution.json`, `epic-delivery/v1`)
uses `external_reviewed` child merges. It stops at `awaiting_external_merge`
with dependants queued, and has no native integration, probe or green final PR.
`epic-native` never stops at that boundary. The two keep separate configuration
and recovery entries, and neither turns into the other.

## Non-claims

These notes describe the operating procedure only. They make no product claim,
no live-acceptance claim, and no claim that any run passed.
