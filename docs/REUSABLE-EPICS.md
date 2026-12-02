# Reusable DEV epic templates

The installed `epic-template` profile allocates a canonical root UUID and freezes
its effective configuration before admitting its children. Each root owns
`collegium-integration/<root UUID>`; child PRs target that ref. The final result is
a checked PR to the configured final branch. A green final PR does not authorize
merging it.

The template catalog is installed configuration, not part of a task request.
Existing roots keep their original registered template when the current template
changes. Keep the original root and operator receipt when observing or resuming.
Changing a graph after admission requires a new explicitly scoped intake; replay
must not rewrite task acceptance or broker pins.

## Resource claims and dependencies

Use non-overlapping path claims and `resources: []` for tickets known to be independent.
`resources: null` conservatively claims the entire repository and serializes work.
Named shared resources serialize tickets that claim the same resource. All cases
also obey project, repository and epic concurrency limits.

The graph input uses `schema_version: "epic/v1"`, `version: 1` and
`strategy: "integration_branch"`. For A/B -> C, A and B have `depends_on: []`; C has `depends_on: ["A", "B"]`.
C becomes eligible only after both reviewed child PRs are integrated into this
root's branch. PR readiness alone does not satisfy the dependency.

## Manual operation

Run the operator from a checkout of the installed source revision. It uses DEV's
local sign-in to submit remote operations; it does not run a local controller or
read the project's control secret. Download or generate the exact disabled
`working-artifacts-settings.json` for `--config`, or omit `--config` for the default
DEV project. The installed template catalog selects the executable root policy.

```sh
PYTHONPATH=src uv run python -m collegium_pipeline.operator preflight \
  --lane epic --profile epic-template --receipt /tmp/epic-preflight.json --summary

PYTHONPATH=src uv run python -m collegium_pipeline.operator start \
  --lane epic --profile epic-template --input /path/to/graph.json \
  --receipt /tmp/epic-start.json --summary

PYTHONPATH=src uv run python -m collegium_pipeline.operator observe \
  --receipt /tmp/epic-start.json --summary
```

Use a fresh receipt path for every submission, then keep that receipt and use
`observe --receipt` to inspect its original remote request. Submitting with an
existing receipt path is refused; do not make a new start merely because an
observation timed out.

While start runs and its initial snapshot exists, use `status`, `cancel` or `drain`
with `--lane epic --profile epic-template --run-id <canonical-root>` and a fresh
receipt path; the operator selects the independent installed control channel.
Use `resume` with the original root and a fresh receipt after accounting for its
previous native run. Cancelled or drained roots cannot resume. A queued or
timed-out observation is not evidence that the remote run stopped.

When the manual epic observation window expires, the controller checkpoints a
paused epic instead of cancelling it. `observation_window` records the exhausted
deadline, original native run and required `resume` action. No new work starts;
existing worker identities, active claims, candidates and PR evidence remain for
reconciliation. Already admitted turns retain their own stage limits. Account for
the previous native run before explicitly resuming the same root. Resume opens a
new bounded observation window without resetting token, job or repair budgets;
restarting the same native run does not renew its deadline. Explicit cancel and
drain remain irreversible operations.

If the final target advances, `waiting_final_target_refresh` is an explicit
paused hold, not a green final PR. `finalization_hold` reports the admitted and
provider-observed target SHA plus the integration head. The controller checks
this before admitting combined quality and rechecks on a publication failure.
Both automatic and manual final publication share this boundary. It preserves
child/worker identities, original target and quality receipts;
unresolved effects retain their claims. A target-revision policy and fresh
combined quality are required before publication. This hold does not grant a
refresh capability: repeated resume cannot rewrite the target or bypass it.
If the exact admitted target becomes accessible again, explicit resume clears
the active hold and retains its historical event. Cancel/drain supersedes the
obsolete target-revision action. A configured finalization remains
`publishing_final_pr` until its own exact final PR/CI proves readiness; combined
green alone cannot persist `ready_for_acceptance` for that flow.

`--summary` is advisory and omits preflight details and nested final PR evidence.
Observe without it or read the full receipt to assess scopes and acceptance.

## Canonical intake and approved decisions

Jira intake uses `start --jira KEY` and the installed mapping. The issue's
canonical key and immutable ID come from the same authoritative response. Key/ID
replays retain the original graph and template; changed acceptance is refused.

Investigate approval defaults to the existing working target. Installing a catalog
does not switch approval targets. Selecting the template target requires an
explicit compatible `decision-policy.json`; proposal and target validation
commands must match. Preview fixes the graph strategy before approval. Handoff
verifies the person, source approval, signature, exact graph and retained target,
then admits a paused epic. A separate manual resume grants delivery. Ordinary
snapshot or ticket intake cannot occupy reserved decision identities.

## Installation and evidence

Namespace helpers are separate paused child and integration roles with one App
repository grant and the project control key. Their provisioning receipts bind
actual files, target and triggers. Bundle generation rejects stale receipts or
reusing a retained helper ID with another pin, role or ceiling. Final publication
uses the ordinary final-only broker.

Show the DEV installation plan and digest before applying it. Verify installed
code against the merged source, helper scopes, template version and paused
statuses afterward. Preserve existing literal helpers and their checkpoints.
Record local fixtures, native preflight, active execution and completed green PR
acceptance separately; one does not prove the others.
