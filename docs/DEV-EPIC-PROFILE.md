# Explicit reusable integration-branch profile

The optional installed `epic-delivery/v1` profile selects one repository and an
owned `collegium-integration/<uuid>` branch, its ordinary final base, separate pinned child/final
App brokers and explicit reviewed-PR targets. Select `--lane epic --profile
epic-integration` with the remote operator. `preflight` verifies Jira access and
both broker scopes and the actual final-PR workflow-list read without agents; `prepare --input GRAPH` accepts a normalized
`epic/v1` graph with `strategy: integration_branch`. It uses the common Epics
scheduler, canonical ticket identities, path/resource ceilings and existing claim
registry. Direct-to-base graphs remain unchanged in existing profiles.

The packaged policy contains only the overlay; existing working settings are
reused. A compiled source mirror documents the exact effective configuration and
is not carried twice in code.files. Task/worker/effort settings are inherited;
request data cannot supply a different broker, repository or target branch.

Create/adopt the integration ref explicitly before admission. Admission verifies
that both refs exist and the integration ref contains the actual final base,
then freezes their identities, target SHA, graph and policy digests in the durable
journal. The same source/graph repeats to the same root. Another active graph
cannot take the same integration ref. Cancel/drain closes that ownership; retain
accepted ready-for-owner graphs until explicit owner closure.

The initial merge policy is `external_reviewed`: child PRs wait for actual reviewed
merges; a ready PR alone never releases dependent work. This profile grants no
merge endpoint or direct integration/default-branch commit. Ordinary brokers
accept only the disjoint `collegium/<uuid>` task namespace. Generic automatic integration authority and
the native long epic start loop are separate remaining delivery work. Preparation
and control must not be reported as a completed one-start epic acceptance test.

After combined integration validation/review and current CI, the generic final PR
policy derives from the admitted graph and destination, not fixed fixture heads or
A/B/C names. Changed destination SHA holds publication. Final-PR checks verify
actual branch/repository IDs, root marker and final-PR-specific CI. Interrupted
final branch/PR actions reconcile against the frozen epic record with no writes;
recovery never depends on a nonexistent ticket delivery row for the epic root.
The final merge remains an owner decision.

The DEV instance uses only `serhii-nochevnyi/collegium-pipeline` with the existing
working path ceiling. It selects no product Jira pilot and does not change PR895.
All automations, including the dedicated child and final-publication brokers, stay paused.

Preflight uses only the granted `searchJiraIssuesUsingJql` reader for a configured
Jira cloud: one result, issuetype field only. It does not require the ungranted
accessible-resources tool. No Jira mapping reports no Jira read verification and
requires no MCP connection. No grant or filter expansion is needed.

## Long execution start

Select `--profile epic-execution` with the manual operator's epic lane. `start`
accepts a graph, or a Jira key through `--jira`; `resume` observes the same root.
The installed native controller drives the common DAG and preserves checkpointed
worker ownership and a durable deadline. Status, cancel and drain use the independent
control automation while start runs. Schedules remain paused and each execution
requires a person-started DEV request. The historical epic-integration start retains
its admission-only behavior.

The new profile inherits working-artifacts, including lint, formatting, tests and
authenticated candidate transfer. It retains external_reviewed child merges: once
all runnable children await merge, start returns awaiting_external_merge with
remaining dependencies queued. This is an explicit operator boundary, not a green
final PR or permission to merge. Resume re-observes the same graph and existing
child PRs. Native integration bootstrap, signed merge authority and actual combined
CI remain separate unfinished work in DEV-GENERIC-EPIC-EXECUTION-PLAN.md.

## Native integration capability (explicit opt-in)

The `epic-delivery/v2` definition in `config/dev/epic-native.json`, when present,
selects `--profile epic-native`. It inherits working-artifacts and adds a separately
pinned integration App broker. Existing v1 and epic-execution admissions keep their
original configuration and external-reviewed merge policy. The main bundle does
not enable this profile merely because the implementation exists.

The v2 broker binds the accepted graph, child identities, configuration, target,
policy and semantic action. New writes require the exact current attempt of the
person-started paused DEV controller. Signed read proofs cannot be promoted to
writes. Bootstrap happens after durable admission; an unowned seed is adopted only
through the checkpointed write path. Unknown outcomes are observed without replay;
if seed ownership itself is lost, the controller conservatively holds rather than
inferring an acquired lease from a ref that happens to equal the target.

Ready children integrate serially after their independent validation/review and
provider-pinned CI. A stale sibling refreshes only its graph-owned child branch,
preserves accepted candidate bytes and modes, and repeats validation/review/CI on
the new revision without consuming a code-repair attempt. Dependencies still
require actual merged lifecycle and Git ancestry. Integration never grants a
merge or push to the final/default branch.

A separate graph-owned draft CI probe opens after the first child integration.
Only its own current-head workflow suites from the pinned providers satisfy
combined CI. Final publication still requires independent combined quality,
frozen-base scope checks and the final PR's own current-head CI. The controller
then closes only its exact unmerged probe; a long start returns ready only after
that closure is durable. Interrupted closure preserves the closed receipt instead
of replaying the cached open result. The final PR remains unmerged for owner review.

Repeated legacy settings are transported in a bounded lossless XZ/Base85 envelope;
raw source mirrors and configuration digests remain unchanged. The installed
operator checks the same effective settings. Every automation remains paused.
Live native integration acceptance is tracked separately in
`.planning/DEV-NATIVE-INTEGRATION-WIRING-PLAN.md`; source tests are not a live proof.
