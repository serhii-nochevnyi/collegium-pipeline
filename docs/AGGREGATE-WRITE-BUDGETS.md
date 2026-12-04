# Aggregate write budgets

This describes the local aggregate admission implementation. It does not enable
aggregate mode or claim that the current DEV installation has accepted it.

`policy.write_slots` reserves a bounded number of distinct logical writes for
**each canonical run**, for the lifetime of that admission. It is not a concurrency
limit. `Ledger.reserve` allocates these effect identities before execution;
`prepare_write` consumes an unused identity. A successful settlement preserves its
terminal result and does not turn it back into an unused slot. Repeating the same
logical action uses its original identity rather than another slot.

Size this policy before pinning the source and admitting the run. Do not edit the
policy, replace an epoch, discard receipts, or create another root to bypass an
exhausted admission. Additional work needs an explicitly reviewed policy/lifecycle
decision; a timeout or missing reply does not replenish the budget.

For example, the sibling-refresh service scenario has these writes:

| Canonical run | Logical writes | Required slots |
| --- | --- | --- |
| Epic | Seed integration ref, merge A, refresh B, merge B | 4 |
| Child A | Create branch, candidate commit, open PR | 3 |
| Child B | Create branch, candidate commit, open PR | 3 |

With `write_slots: 4`, all three runs reserve four slots each: twelve slots in
every shared applicable domain, even though this scenario uses only ten. Existing
admissions and consumed writes in those domains must also fit their configured
`ceilings[domain].writes`. The test freezes a ceiling of sixteen before binding;
it never increases a limit in response to a denied write.

This example excludes C, CI-probe creation/closure, final publication, additional
candidate commits, CI fixes, Jira writes and target refreshes. Count those actions
in the corresponding canonical run before choosing a working policy. Token,
stage-job and active-worker ceilings remain separate constraints; satisfying the
write budget does not satisfy those constraints or establish a USD cost estimate.

The current policy accepts `write_slots` from 1 through 64. If a valid workflow
cannot fit that bound, stop at the admission boundary and design its lifecycle
explicitly. Do not recycle terminal identities or silently downgrade quality gates.

Implementation: `scripts/aggregate/ledger.py` (`reserve`, `prepare_write`,
`settle_write`), `scripts/aggregate/writes.py`, and
`tests/test_aggregate_refresh.py`. Native owner/key custody and live installed
acceptance remain separate release gates.

## Target revision and original probe closure

A one-child scenario that refreshes its final target needs seven epic writes:
bootstrap, child merge, probe creation, target revision, final branch, final PR,
and original-probe closure. Its child needs three writes separately. With
`write_slots: 7`, the two admissions reserve fourteen shared slots; the local
fixture freezes a shared ceiling of sixteen before either admission. Counting
ten actual effects does not mean that each run needs ten slots.

Target adapters retain the canonical epic configuration while using a separately
pinned helper transport. Literal and repository target revision/probe-close
requests are admitted only through their exact typed adapters. The original signed
request is reconstructible from the prepared witness; the aggregate witness stores
its digest and original writer rather than duplicating the entire payload.

The target checkpoint hook delegates an exact `tick` for the same root to the
existing write-ahead store. This persists admission progress and creates no target
write permit. Only the exact prepared effect checkpoint can create that permit;
physical submission still consumes its aggregate write identity and rechecks the
source, helper, request and current owner.

Recovery uses the original consumed writer/helper response plus typed Git/probe
readback. It does not need a live Controller and does not resubmit a missing or
uncertain write. A completed repeat retains the original commit/PR/effect identity.
Matching visible Git state alone is insufficient causal evidence.

These contracts do not establish native installation, permanent future-effect
fences, unused-slot finality or full epic acceptance. Those remain separate gates.

The runtime builder includes `aggregate_targets` in DEV, where aggregate settings
are supported. Legacy PROD profiles reject aggregate settings during configuration
validation and omit that unreachable adapter from their inline archive. Existing
PROD runtime sources remain byte-identical, while DEV isolated-runtime imports
exercise the adapter. Script/decompression limits and the DEV-only carrier cutover
rule are unchanged.

A validated authority renewal after a pre-submission checkpoint or helper-scope
failure appends a signed witness linked to the prior seal and its exact
`broker_not_started` proof. It does not replace the original witness or allocate
another logical write. An existing physical consumption or unresolved old-wire
submission prevents this transition. Recovery validates historical links before
selecting the effective original request, including after the renewed write has
legitimately consumed its permit.

### Namespace child draft and ready capabilities

Profiles with `pr_draft: true` or `repair_pr_mode: draft` use
`epic-namespace-policy/v2`. Its explicit `child_pr` booleans freeze the initial
PR draft mode and permission for subsequent draft/ready transitions. Both helper
roles carry the same ceiling; only the child role executes those transitions.
Without these settings, policy v1 remains in use and refuses mode changes.

A mode-enabled profile needs separately reviewed helper code and pins. The build
selects the current native PR-mode writer for this capability and retains the
immutable v1 writer for existing profiles. Never update an old helper in place
or copy its approval digest to a new policy. Installation still requires fresh
matching provision receipts and claims.

Each actual mode transition consumes one lifetime write slot in the child root
and shared epic budget, just like branch, commit and PR publication. For example,
branch + candidate commit + draft PR + ready + draft requires five slots, before
any later repair commits or mode transitions. Readonly recovery of the original
successful helper response does not consume another slot or issue GraphQL again.
The visible mode alone is insufficient to settle an uncertain original action.

### Literal integration profiles

An explicit `epic-delivery/v2` profile with `child_merges: signed_integration`
uses the canonical epic root budget for a fixed integration branch. Admission
validates its complete root/child task map, frozen profile, integration/final
branches and `epic_nodes` ownership separately from namespace-derived profiles.
The literal helper receives the original signed `EPIC_ACTION` envelope.

Each integration helper mutation consumes one root write slot. For example,
bootstrap + one accepted child merge + CI-probe creation needs three root slots;
child branch/commit/PR publication has its own child accounting. Reserve later
refreshes and other actions before starting the root.

Readonly recovery validates the original sealed wire and successful native helper
producer. The public recovery entry obtains the original native identity from
that authenticated artifact, so it needs no live controller or session identity
environment. Pass its explicit control key and original artifacts. Recovery does
not allocate another permit, post another helper mutation or change the journal;
a resumed controller can subsequently synchronize the observed result.

A later native attempt may append a linked, signed witness only after an exact
`broker_not_started` proof and verification that the previous wire has neither
submission intent nor consumed permit. Historical seals remain immutable and are
validated on recovery. Unknown, submitted or consumed effects cannot use renewal
as replay permission.

Read-only literal recovery also recognizes the pinned original helper's exact
`broker_pre_effect_refused` receipt. It returns the no-effect evidence without
recording journal events or releasing aggregate reservations. The resumed owner
must persist and account for that evidence separately; an ordinary HTTP 400 or
current Git absence is insufficient.

### Permanent retirement after an authenticated broker refusal

For fixed-branch and namespace-derived aggregate epics, the owner can reconcile a pinned helper's
pre-effect refusal during ordinary resource settlement. It re-reads the exact
signed original request and native producer; caller-supplied evidence is not an
input. A successful current effect or an earlier unresolved attempt cannot be
retired this way. The public recovery observer remains read-only.

The owner records an immutable `aggregate-write-retirement/v1` barrier, checkpoints
it, then submits the original action's `absent` settlement. Both broker admission
and physical permit consumption reject that semantic action permanently. The
original lifetime slot and queued/consumed identities remain in history; no new
worker, commit, helper call or PR is created by settlement. Other admitted actions
retain their own limits and quality requirements.

Native source registration must explicitly include a `write_abandonment_guard`
whose `schema_version` is `aggregate-write-retirement/v1` and whose
`approved_digest` equals the reviewed source pin. An unregistered source cannot
settle a write as absent. The native actor independently checks the committed
barrier, exact root/config/binding/owner/descriptor and all original attempts, then
rechecks that proof before committing. Receipt-only journal changes preserve it;
a later success or unresolved attempt invalidates it.

The epic cloud entry supplies the explicit control key and original artifact
location to its controller after restore. Missing dependencies leave settlement
held. Both profile types use the authenticated original envelope and existing
context artifacts; namespace recovery neither uploads a cache nor changes the
journal. Namespace role/ref/payload and literal graph/children remain separately
validated.

The same owner-side barrier applies to native branch/commit/PR and draft/ready
publication after an authenticated typed refusal. Its descriptor comes from the
original recorded effect attempt. Namespace children reconstruct the immutable
signed child witness; final epic publication reconstructs its exact signed final
role and accepted revision. These readers do not prepare a new authority or
upload context. Standalone publication uses its original native helper request.
Ordinary scope errors, missing receipts and provider absence remain held, and an
earlier unresolved semantic attempt still prevents absence settlement.

Signed target revision and original-probe close use the same retirement protocol.
The owner selects the fixed or repository-scoped adapter from its original sealed
prepared schema, reconstructs the exact aggregate submission witness with an
observation-only constructor, and validates the original pinned typed refusal.
It never invokes `perform`, prepares a new witness, or retries the target write.
Changed target/payload/config and missing original receipts remain unresolved.

Metered Jira create/link/transition can be retired only after a positive
reviewed-source refusal in the guarded SDK's final pre-socket permit checks.
The proof binds the exact semantic descriptor, original HTTP intent/wire, SDK
source hash, DEV endpoint and native source/code pin. A source-recorded tools/call
submission or reply excludes absence. The positive refusal is durably checkpointed before its exception propagates.
Broker and projection recovery verify that preserved proof before requiring a
success receipt or contacting Jira. Metadata-only recovery does not call Jira;
the same registered permanent source guard/checkpoint/independent absence protocol
then fences later broker admission and the saved SDK caller itself.

This covers that explicit before-socket cutpoint. An ordinary HTTP/MCP error,
including 404, timeout, lost response or missing remote issue, remains uncertain
and cannot release the original reservation as absent or authorize a retry.
Other before-connection failures without positive proof remain held too.
Installed native acceptance remains a separate gate.

### Read-only source registration preflight

Working and epic preflight include an `aggregate_admission` snapshot when the
profile uses aggregate admission. It reads the pinned paused source and authority
code through GET only, checks the native authority command/secret boundary and
its `aggregate/settings.json`, then matches the exact policy, registered source
pin, repository ID and recovery store. The actor and diagnostic share the same
source-registration validator. Signed integration requires a registered
`write_abandonment_guard` matching that reviewed source digest.

Public ticket driving actions and epic start/resume/tick paths repeat this check
before initializing paid-worker admission. Missing or changed registration fails
explicitly. Cancel/drain and observation paths retain their existing owner and
reconciliation checks; fresh-admission readiness does not disable them.

The returned `ready` is scoped to `aggregate_source_registration`. It is not a
reservation, native grant or full delivery-readiness verdict. No session, model,
helper run, checkpoint or external write is created by the diagnostic. Key
visibility remains unverified, billed USD enforcement remains false, and the
configured unknown-cost mode is reported explicitly. Native usage, consumption,
quality, current-owner and settlement gates still apply independently.

Correct missing registration through reviewed source/authority deployment,
matching pins and an explicit migration when an existing journal's binding changes. Installation and native combined acceptance remain
separate gates. The existing namespace observation-identity decoder now resides
in the DEV aggregate closure; native namespace profiles are DEV-only, and legacy
namespace recovery behavior and archive bounds are unchanged.

Retired Jira projections remain explicit non-successes, but their matching
semantic `effect_not_started` fact makes them known not started for delivery
and later projection-plan admission. They are never recorded as projected.
The public projection-reconcile action forwards its explicit platform HTTP
client; signed tick restore verifies Jira refusal evidence with or without a
profile registry, and unknown frozen profiles still refuse recovery.

Refusal verification correlates the recorded source run and attempt with the
pinned native source code. The guarded HTTP intent and its exact sequence are
captured in one journal transaction. Export repeats settle an already recorded
positive refusal before re-reading earlier successful creates or links; a later
Jira read failure cannot strand that no-write settlement. No ordinary error or
missing remote issue becomes absence evidence.

Fresh metered Jira create/link/transition writes require the same registered
write-retirement guard before reserving their semantic write slot. Read-only
reconciliation of an existing intent remains available without admitting a new
write. The original HTTP intent now binds both the source pin and exact native
writer; another valid attempt at the same code version is not interchangeable.

A cold journal containing a metered projection cannot use the legacy apply
adapter, even for a different requested plan. It requires its aggregate
controller. Core projection refusal responses preserve `kind`, `action_id`,
`plan_digest` and explicit `status: not_started`; no projected success is implied.
Without a profile registry, extra tick-refusal reconciliation is restricted to
the checkpoint root. An unrelated old frozen profile does not expand that scope.

Flat tick restoration verifies only the recorded positive refusal identities,
using their exact original broker attempts. It does not reconcile unrelated
later error replies on the same root. Registered-profile recovery retains its
existing full-journal behavior. A settled export preserves `not_started` on the
affected issue/link and the export record, and the public handler returns that
state with a structured held reason rather than leaving `creating` visible.
The complete legacy catalogue remains in its bundle-size regression test.

Already durable permanent Jira no-write barriers use the same local
`effect_not_started` recovery fact as registered-profile recovery, matched to
the original descriptor/root/config. This allows importing that fact without
revalidating an old run against a new deployment version; it grants no new
write and does not settle a pending authority reservation. Public repeats can
return an already acknowledged absence from its exact original settlement
receipt before flushing unrelated later writes. Projection apply returns an
explicit `not_started` result after retirement instead of aborting its result
stream. HTTP intent existence checking and insertion share one transaction;
native controller execution remains serialized.

A completed absence requires its exact acknowledged authority request and
prepared receipt both before and after a flush. A permanent no-write barrier
alone is not evidence that the shared write reservation has been released. The
receipt lookup selects its `(root, key)` directly instead of scanning unrelated
admission phases. Recovery also rejects conflicting local submitted/reply facts
before accepting an already permanent no-write fact.
