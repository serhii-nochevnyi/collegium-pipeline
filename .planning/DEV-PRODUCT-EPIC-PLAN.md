# Reusable epic delivery profile and integration authority

Status: next master-plan implementation slice after runtime packaging prerequisite.
Existing generic Epics DAG/claims/dependency scheduler is usable; ordinary working
profile targets main and waits for real reviewed child merges. Existing isolated
working-epic adapter, merge receipts, seed/history and final PR policy are fixed to
A/B/C service fixtures. Do not relabel them as product-configurable completion.

## Required resulting behavior

A separately installed versioned epic profile pins one repository/repository ID,
Jira mapping/path ceiling, integration strategy and branch, child PR target, final
PR base/target and independent review requirements. Arbitrary valid bounded DAGs
use the common ticket engine and canonical claim registry, not fixture names/files.
The selected strategy/configuration is immutable at admission. Existing ticket,
service, source-publish and product-pilot configurations stay valid/frozen.

An integration-branch strategy routes child PRs to an explicitly owned branch;
combined acceptance checks the actual accepted integration head, then a final PR
targets the configured ordinary base. Direct-to-base must be a distinct explicit
strategy, not silently inferred from coincident branch SHAs. Unknown/inaccessible
branches, broker scope, rules/checks or missing review policy hold before paid work.
No fixed expected content or hardcoded A/B/C graph is part of the generic adapter.

Child merge policy is explicit and independent of PR creation. Under the owner's
standing no-product-merge instruction, product defaults await external reviewed
merges; dependency admission observes actual merged lifecycle and ancestry. Do not
turn a green child PR into a satisfied dependency. Add separately bounded automatic
integration authority only for explicitly owned integration branches, signed
accepted graph/node/current-head evidence, live checks, compare-before-push and
unknown-outcome reconciliation. It never grants default-branch/final product merge
permission. Own-repository service verification may use checked authorized merges;
no product ticket/pilot is selected by this configuration work.

## Implementation sequence

1. Free transport capacity without dropping source/gates (DEV-RUNTIME-BASE85-PLAN).
2. Define/validate the versioned profile and materialize an execution configuration
   and separate final-publication policy. Pin installed broker identities and scope;
   branch creation/adoption must be an explicit signed/durable action with readback.
   No event can supply arbitrary repository, broker, target or mutation payloads.
3. Integrate profile selection into native epic prepare/import/status/control,
   runtime profile registry and independent control. Preserve the same durable
   journal/claim ownership and canonical ticket collision behavior. Exact trusted
   installed profiles, rather than user event fields, choose changed base/broker
   scope during recovery; retain original config and origin evidence.
4. Replace fixed-head/fixed-epic final policy only for this explicit profile with
   admission-frozen target/graph/base bindings. Fresh acceptance/child ancestry,
   current integration/base refs, path union, independent combined review/validation
   and final-PR-specific current CI remain mandatory. Final merge stays owner-only.
5. Add generic integration adapter authority and durable reconciliation separately
   from fixture service grants. Retain the current-base sibling recheck behavior,
   integration serialization, late-result fencing and no retry on unknown push.
6. Check a small own-repository arbitrary-node service DAG on installed DEV, actual
   dependency ordering and final PR to green, using reviewed test-only paths. No
   fixture adapter, host candidate repair, arbitrary product writes, effort retests
   or broad edge campaigns. Retain source/revision/quality and exact remote receipts.

Each increment has focused tests, independent review, exact-head source CI, normal
checked own-source merge and reviewed DEV installation. All automations stay
paused; PR895 and product branches are untouched. Full completion still includes
external-event reconciliation, operations, budget honesty and deployment acceptance
from PORT-COMPLETION-PLAN, not merely this profile's parser or service graph.

## First implementation increment

Implement the typed profile, common graph strategy, admission/frozen destination,
branch ownership, trusted paired-base recovery and generic final PR policy/recovery.
Package the policy overlay without duplicating working settings in code.files.
Create one ordinary paused DEV integration broker (no merge endpoint), then verify
native preflight and non-fixture graph admission/repeat/cancel after installation.
This does not complete items5/6: automatic integration and native long epic start
with current-head repair/control/recovery remain subsequent implementation.
