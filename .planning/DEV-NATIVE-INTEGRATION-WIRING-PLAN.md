# Native generic integration wiring

Baseline: PR42 foundation after PR41 native long-start/control. Full active goal
and DEV-GENERIC-INTEGRATION-PLAN remain unchanged. Current DEVv42 still uses
external_reviewed; foundation source alone grants no writes or native acceptance.

## Explicit profile and roles

Preserve epic-delivery/v1 and existing epic-execution config bytes and recovery
registry. Add epic-delivery/v2 with signed_integration, separate pinned integration
App broker, explicit required check→App mapping and an epic-native manual profile
inheriting working-artifacts. Normal child commit/PR brokerage remains separate;
no default/final branch push or final PR merge permission is added. Pin all new
code/targets/secrets/scopes, keep every automation paused and show exact plans.

The native action helper packages only its standalone contract and App adapter.
Expose PIPELINE_CONTROL_KEY only to that pinned helper, never workers. A proof for
a new write must bind and verify a current person-started native owner; a stopped
old controller's queued proof cannot write after graph closure. Observation-only
recovery may inspect older authority but cannot launch a new push. Read the actual
platform persistence behavior before claiming lease recovery after executor loss.

## Durable bootstrap and recovery

Do not issue bootstrap inside Epics.admit's open SQLite transaction. Persist root,
accepted graph/node identities, exclusive canonical ownership, frozen target and
expected ref/seed first, checkpoint them, then perform typed ensure. Read the
broker lease and validate any signed prior cancelled/drained owner against the
canonical journal before handoff. Preserve target/child/policy/config bindings.
The existing administrative seed receipts are historical setup only.

Use PRBroker-style typed durable intent/effect/done descriptors. Introduce a
specific epic-integration recovery branch before reconcile_broker's existing
root→final-publication dispatch; it must never mistake an integration action for
final PR creation. Unknown RPC/push outcomes always use explicit GET observe and
actual ancestry/receipt readback. Do not retry EPIC_ACTION merely because a ref is
still at the old head. A confirmed not-started action may proceed only through the
existing reviewed unstarted policy. Bind supervisor/current native attempt without
changing graph or candidate identity.

## Serial merge and sibling refresh

Integrate only ready_for_acceptance children with exact current head/base, accepted
scope, validation/review and current provider-specific CI. Use foundation signed
tree/parent receipts and actual merged ancestry to release dependents. Never use
PUT pulls/{id}/merge; never redirect a destination from mutable PR base metadata.

Ordinary standalone base_refresh rejects epic children and existing PRs; retain
that guard. Add a graph-authorized child-refresh action with explicit old child
head and new integration base. Its write destination is the graph's exact
collegium/{child_uuid}, not an arbitrary branch. This is a separate explicit role
in the new policy, beyond the foundation's literal integration-ref action. Preserve
normal fast-forward history and signed parents/tree readback. Compare new base to
merged tree to ensure only accepted child paths remain. After refresh, invalidate
old revision-specific validation/review/CI and rerun required quality without host
candidate repair. Do not infer native refresh from the offline test's manual Git
merge (that was a broker precondition proof only).

## Actual combined CI and final publication

Integration pushes alone do not trigger this repository's workflow. After the
first accepted child merge, create a durable graph-owned CI probe PR from the
literal integration ref to the frozen final target. A seed identical to main has
no diff, so avoid creating a probe before the first merge. Later integration
pushes update this probe and must have actual exact-head pull_request workflow
runs. Treat its identity as distinct from the final PR. If a separate branch is
needed, use a stable graph-owned UUID role and journal it; never create ad hoc
probe branches on retries.

Give probe creation/observation/closure a separately scoped signed capability.
Existing final-publication broker has GET/POST only and no close grant; do not
silently route PATCH through it. Final validation/review must cover frozen final
base..actual integration head, then publish the final PR and require that PR's
own current-head CI. Close only the graph's unmerged probe after final acceptance.
No merge of the final or product PR, including PR895.

## Packaging and acceptance

Measure code.files against256000bytes with the new runtime/profile/helper. v42 is
251804bytes; do not raise a limit or drop old recovery profiles. If needed, compact
repeated settings with a checked decoder preserving exact compiled configuration
semantics and operator verification of installed profiles. Keep old mirrors and
pins immutable. Review the exact scoped map, canonical CI and source merge before
DEV installation; all schedules stay paused.

Fresh arbitrary-node service graph (not old admission-only or cancelled fixtures):
one installed manual start must demonstrate actual worker overlap, dependency
hold, native bootstrap, serialized accepted integration, sibling refresh, real
combined CI, independent quality and final green PR. Exercise status/cancel/recovery
within normal combined behavior and retain authoritative IDs/SHAs/receipts. Keep
remaining full-port events, operations/budgets, deployment and A01–A20 acceptance
open; neither offline tests nor one epic proof completes the whole port.

## Implementation increment

Native v2 wiring now covers checkpointed bootstrap/merge/refresh, exact current
native-attempt authorization, purpose-bound signatures, observation-only unknown
reconciliation, child capacity revalidation and independent revision quality.
The graph-owned draft CI probe is created after the first accepted integration;
combined evidence selects its exact PR suites and pinned providers, with no legacy
status substitution. Final publication/own CI and durable probe close are part of
the long-start boundary. An already-closed receipt survives interrupted doc save.
No missing lease is acquired by a read; an unowned-at-seed observation returns
false, ensuring fresh adoption uses a checkpointed typed write. Missing seed
ownership after an unknown effect conservatively holds until reconciled.

Source package adds lossless bounded profile packing to preserve all historical
settings while fitting the complete 256000-byte code.files ceiling. Native v2 is
opt-in only; this source increment does not create config/dev/epic-native.json or
install/grant a new helper. The fresh installed full-DAG acceptance remains next.
