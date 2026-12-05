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

## Preparing a code upgrade without resetting accounting

`scripts.aggregate.bindings.capture_upgrade` reads the exact reviewed paused authority
through the caller's DEV Viewer access. It requires an idle native owner, a
successful current-code producer and a stable committed state version before
and after downloading the bounded archive. It binds the whole archive, every
state part and the complete ledger snapshot by digest. Its obligation counts
include spent jobs, reserved/submitted jobs and writes, open roots, retained
submit receipts and unacknowledged responses. No row or receipt is discarded.

This capture is an input to preparing a reviewed upgrade, **not an executable
migration**. It changes no binding, policy epoch, ledger, source journal or
installed script, grants no submission, drains no queue and does not fence a
later writer. The coordinated authority and source transition is implemented in
this branch and described below. It revalidates the captured native base,
preserves the exact old obligations and receipts, and requires a durable native
transition. Its installed DEV acceptance remains unverified. Binding and
policy-change refusals remain in force outside that reviewed transition.

The local basic case preserves settled usage alongside a submitted uncertain
job/write and retained responses. It is not evidence of installed DEV migration.

### Authority producer transition

The authority entry recognizes the exact manual event
`{"action":"aggregate","operation":"upgrade"}` only with a pre-upgrade
capture stored as `aggregate/upgrade.json` in the reviewed successor code. The
native code API must contain that same plan. A task cannot supply a replacement
plan in its event. The current executor must be paused, person-started, running
its current code and loading the captured native base. Its fixed authority ID,
project, policy and epoch stay unchanged.

For the first transition, the highest native state version, original successful
producer/attempt/code reference, loaded archive, every part and ledger digest
must match the capture. Existing state MACs are verified with the runtime's own
key. The transition prepares a status heartbeat with the new producer context;
ledger rows, retained submit receipts and unacknowledged responses must remain
identical. Execution and native base are checked again before the existing
atomic state write. Stdout remains a prepared result requiring successful native
commit, never a submission permit.

A repeat after a committed current-code producer uses ordinary current-code base
verification and writes another contextual heartbeat. It cannot reinstall the
captured old snapshot over newer state. This authority-only transition does not
itself migrate source/client bindings or resolve older request receipts. Those
implemented components are described below and remain mandatory before new work.
The local entry/repeat case is not installed DEV acceptance. No upgrade plan is
included in the ordinary generated bundle by default.

### Original retained responses after an authority code upgrade

Capture v2 additionally binds each retained response's receipt digest to its exact
original producer, code reference and request digest. It derives that bounded
map from the current approved native archive and the successful original manual
run, not from task-supplied history. Capture v1 still supports the authority
producer transition; it does not authorize historical-response observation.

When the current approved authority still retains an older response, its reader
can use the v2 capture embedded in reviewed successor code. The first native transition verifies the complete captured predecessor and
recomputes the exact map from its retained responses and successful original
runs before committing. Later readers require a genuinely committed current-code
producer, the exact receipt/request digest in that reviewed map, and that same
receipt still retained in the current outbox. The original run, item, attempt and
manual event are checked at the captured code reference; current state is fenced
after these reads. Upgraded code refuses initialization over missing native
history, so a deleted history cannot reset accounting. Reading does not depend
on retention of the old archive after the verified transition. Missing or
conflicting lineage remains held; arbitrary historical code is not accepted.

This observation grants no ACK, submission, permit reuse or binding rewrite.
Client journal migration and original per-request binding preservation remain
separate requirements before cutover. The basic native-shaped local transition
and repeated old-response observation do not prove installed DEV acceptance.

### Client journal custody capture

`bindings.capture_client_upgrade` prepares the source side against an already
committed, reviewed v2 authority transition. It verifies the exact journal
predecessor anchor, unchanged owner/project/policy/epoch, current paused idle
authority code, native committed state and the approved upgrade plan. It binds
both the native archive and a streaming digest of the complete logical source
journal dump. Counts cover every aggregate table, including request/ACK states;
original request documents and UUIDs remain unchanged. The native pointer,
local anchor and complete journal witness are checked again before returning.

This capture uses the caller's existing DEV Viewer access and returns neither a
grant nor an executable migration. It does not change the pinned binding, root
reservations, ACKs or claims. The public cutover and historical-custody checks
described below are implemented in this branch. Enabling source upgrades still
requires the reviewed bundle to be installed and its native DEV acceptance to
pass; the local checks alone do not prove that acceptance. The constructor
continues to refuse an unapproved binding change.

### Issued request binding metadata

Fresh `Holds.begin` records the request's authority anchor in deduplicated
sidecar tables inside the original request-creation transaction. The canonical
request document, wire payload and UUID remain unchanged. The existing native
write-ahead checkpoint includes those tables before a POST can be prepared.
Repeated begin keeps the same request and metadata. Reading a legacy request
without sidecar metadata is read-only and uses its still-pinned original global
anchor; it does not backfill historical records implicitly.

ACK preparation/confirmation/rearm, observed replies, one-use claims and
continuation receipt checks resolve the request's issued binding. Native archive
and current-permit reads continue to verify the current approved authority.
Historical reads require `authorize_client_history` to verify the committed
native source checkpoint and complete captured chain; no task flag enables them.
Unapproved constructor rebinding remains refused. Permanent retirement and
source-producer lineage use the implemented coordinated cutover described below.
An anchor switch still requires that approved native transition; installed DEV
acceptance remains unverified.

Admission phases record the same compact issued-binding mapping when their
stable UUID is created, including the interval before `Holds.begin` creates a
client request. The phase document, root reservation and wire request stay
unchanged. Rotation retains the old mapping and creates a new mapping in the
phase transaction. A positively unsubmitted phase is retired against its own
recorded binding; an unknown submitted request remains held.

Worker/write admission and job/root settlement read the root's original binding
from its registered reservation through authenticated client history. They reject
an unapproved anchor or missing native lineage. Restart tests cover the original
attempt resuming its UUID and a new attempt retiring a phase that never reached
begin, followed by one complete
reserve/prepare/submit/ACK sequence and an observation-only repeat. They are local
native-shaped fixtures, not installed DEV migration acceptance.

### Source checkpoint provenance before a code transition

`bindings.capture_source_upgrade` binds the paused idle source's exact code,
the complete committed checkpoint journal, its event prefix and original source
run/attempt. The checkpoint writer identity is read from the archive itself;
the recovery-store producer and source producer are verified independently.
A failed terminal source can still have an uncertain submitted request. Capture
preserves that request and does not drain it, replace it or declare it absent.

The successor authority may include this bounded capture as `source_upgrade`
in its reviewed source registration. `bindings.reviewed_source_upgrade` reads
that registration from current approved, genuinely committed authority code.
It also verifies the authority's original upgrade plan, the successor source
code, exact original source run/attempt, unchanged current store head and entire
original journal. A caller-supplied capture is not accepted by this verifier.
The new authority hash remains in the existing project variable, avoiding a
source/authority code-hash cycle.

Both operations use the compiled DEV Viewer transport and return
`native_grant: false` and `executable_migration: false`. They do not change a
journal, binding, ACK, claim, reservation, platform code or automation state.
The verifier checks the original store head before cutover. A completed cutover
must use its own durable migration record for repeat/recovery; it must not
depend on the old checkpoint staying current or being retained forever.

The public manual action and historical request/ACK/retirement consumers are
implemented in this unpublished source chain, as described below. Installed DEV
acceptance remains required before enabling source rebinding. Current grant and
source-code checks remain strict; adding a source predecessor to the registry
does not authorize an old writer to POST.

The internal `migrate_client_binding` actor authenticates a current native person
run with the exact `deliver/migrate-client` event and admitted root. One SQLite
transaction records the immutable transition and issued-binding maps, preserves
all original request/phase UUIDs and replaces the global anchor. It never changes
request states, root reservations, receipts, ACKs or claims. It completes the
existing native `WriteAhead` fence before returning `checkpointed`.

A failed first fence keeps the prepared transition for the same migration ID.
Retry verifies the original approved person trace and compares the complete old
journal in a memory copy after removing only this metadata transition and its
tick markers. A normal signed recovery marker is accepted only for the exact
captured checkpoint and source identity; original data is never rewritten to
make this comparison pass. A committed migration with a lost response is found
in the authenticated current source checkpoint and returns without another
write, including after signed cold restore.

The actor is wired to the exact public manual bundle action documented below.
Local tests exercise the real signed checkpoint store, cold claim/retirement
consumers and normal restore with native-shaped metadata. They do not prove
installed DEV acceptance; this unpublished chain still requires review and the
remaining combined recovery checks before publication or native apply.

Each migration records the exact predecessor/successor authority code references.
History validation ties every row to its unique transition event and the original
captured event prefix, current compiled source registration and native source
checkpoint. Request and phase metadata is checked against its creation interval;
changing an old request's sidecar tag to the current anchor is rejected. Repeated
root registration retains the original reservation document and registration
event rather than creating fresh credits.

Native ACK authorization accepts an old observation only through that same
committed source history. The source/native ACK test reads the original response
before upgrade, performs the real authority transition and signed source cutover,
prepares a new ACK, runs the authority exchange, verifies commit readback and
confirms the original request. The complete ledger snapshot and submit registry
remain unchanged.

An ACK already in flight uses its own durable ACK-intent creation interval to
resolve the exact historical target authority/code. The original request may
have been issued at a different version. The local ACK row, known native run/item
and intent event/sequence must match the authenticated current source checkpoint.
A missing identity or merely local/uncommitted intent cannot authorize rearm.

The terminal verifier accepts an old code only through this checked source
history. It still requires the exact original native ACK event/run/item to be
terminal, the identical original response to remain in the current authority
archive, stable native observations and unchanged current approved authority.
It does not accept an arbitrary earlier numeric code version. A queued or running
attempt stays held. A verified failed attempt can prepare one fresh ACK UUID;
the request UUID, wire descriptor, receipt and original native identities remain
preserved in their immutable history. The combined local test then executes and
confirms that new ACK without changing the ledger snapshot or submit registry.


Cold continuation, GitHub observation and Jira receipt readers authenticate that
same committed source history before resolving the original request binding.
They do not require a live Controller, and historical journals require native
source access; a missing transport keeps recovery held. Jira reconciliation
passes its platform transport separately from the external MCP connection.
Original claim, request, response and helper/wire causality checks remain in place.

The local cold-reader proof reopens the durable journal after an old response is
ACKed through the real authority transition, authenticates native history and
reads the original observation without changing the journal or checkpoint. It
also verifies read-only request/phase/root resolution and refusal without native
access. This cold-reader check alone does not prove full consumed worker/GitHub/
Jira recovery after cutover. The implemented permanent barriers, historical source
refusal checks and public Controller/migration route are described below; installed
acceptance remains separate from those source-level checks.


Permanent job abandonment and write retirement retain the authority binding at
their own unique permanent-barrier event. They do not inherit an older permit's
binding or change to the current anchor during cutover. Native settlement derives
the timeline from the approved current authority, its upgrade plan and compiled
source history; missing migration context keeps settlement held. Local repeats
use the same authenticated client history without network access inside SQLite
transactions. ACK verification shares this native history validator.

The local combined job proof uses the real dispatch checkpoint guard to refuse
session creation before POST, creates a permanent barrier normally, performs the
real authority/source cutover, and verifies both that old barrier and a newly
created barrier through native-shaped history. Repetition preserves one original
barrier event, unchanged requests and no session/launch. Existing write/Jira
retirement regressions also pass. The later combined Jira cutover cases cover
historical write-refusal recovery locally; installed acceptance remains unproven.


Jira pre-socket refusal provenance can traverse the authenticated source history.
The original fact/intent, SDK pin, wire digest, endpoint and writer checks remain
mandatory. For a historical source pin, the exact fact event must lie in that
source version's captured original event prefix, which is checked both locally
and in the actual native source checkpoint. The original source run/attempt must
be terminal at the exact captured code version; matching the checkpoint producer
also requires its captured attempts/status digest. A later event cannot borrow an
old source approval. No generic old-code allowlist or permission to POST is added.
Current-source facts continue through the existing current-code/native-run checks.

Controller initialization now authenticates a committed migration automatically
before attaching admissions/routes. It still refuses an unapproved anchor change;
rebinding requires the explicit public manual migration command below. Local checks cover
a real captured old command event, refusal of a post-cutover event with the old
pin, and Controller initialization with old request custody and unchanged journal.
Baseline SDK before-socket refusal and post-socket HTTP404 checks also pass.
Consumed Jira write/refusal/cutover fixtures are implemented later in this chain;
their source-level checks do not establish installed DEV acceptance.


A migration import needs custody transfer before external reconciliation: the
ordinary restore path currently reconciles old worker/broker/Jira facts while
staging, before the source binding can change. Jira facts can therefore still
require the old source code, and successful observations could change the full
captured journal before migration's original-journal check. Do not solve this by
marking pending effects reconciled or by a caller-provided skip flag.

`migration_restore_checked` supplies the internal read-only authorization for the
implemented custody-only staging branch. Alongside the signed checkpoint,
artifact and installed-profile checks, it requires the exact native manual-person
migration event, reviewed
source/authority transition and equality of the complete staged journal with the
current authenticated native source checkpoint. Already committed cutovers also
require the complete migration chain and matching original root. Its result has
`external_effects_reconciled: false`; it never imports data, grants an external
action or writes a normal recovery receipt. The public command/import branch
uses this proof as described below. Custody-only receipts remain separate from normal reconciled
receipts, and the delivery replay fence must continue to hold unresolved effects.


The internal signed `restore_checkpoint(..., migration=...)` path now implements
custody-only staging for delivery checkpoints. It retains the normal checkpoint
MAC/profile/artifact/origin checks, then calls the native migration authorization
and compares the selected checkpoint identity/digest. It imports the complete
journal and artifacts atomically, recording only the existing recovery marker.
It does not call worker, broker, continuation or Jira effect reconciliation.

Custody receipts live in `migration-restored`, carry the complete checked native
proof and `external_effects_reconciled: false`, and never populate `reconciled`.
Normal recovery receipt validation explicitly refuses this false flag. Repeat
checks the full native proof and all receipt identities before returning without
another import. Only exact signed-import markers may be normalized in a memory
copy for whole-journal comparison; live event counters/data are never reset.

The combined local case includes an unknown original command, a phase before its
first request, and a real dispatch-guard refusal/permanent job barrier. It imports
the signed checkpoint, repeats unchanged, verifies that normal cloud recovery
still considers the original attempt unaccounted, performs the actual metadata
cutover, and repeats without another checkpoint or migration ID. This is not a
full installed Jira/GitHub acceptance proof. The implemented public command and
normal reconciliation/fence handoff are described below; their source-level
fixture evidence does not establish native installation or acceptance.

The thin entry forwards supplied positional and keyword arguments through a
shared lazy hook. `reconcile_controller`, `cloud_fence`, and `cloud_service`
expose catch-all keyword parameters; introspection does not show the canonical
named keyword parameters or their defaults. The canonical handlers still apply
their defaults. Removing repeated imports reduces entrypoint bytes; compression
settings, profile catalogue, member/decode/script limits and retained generations
are unchanged. Byte-budget evidence applies to the specific build and profile
catalogue checked. No code or bundle from this source chain is published/installed
yet.


The unpublished DEV bundle now routes this exact manual metadata event:

```json
{"action":"deliver","operation":"migrate-client","root":"<existing canonical UUID>"}
```

It requires an aggregate-enabled DEV source configuration, the project Vault
control key and reviewed successor PIPELINE_AGGREGATE_BINDING. The actual native
run must belong to a person at the approved current source code. The entry uses
the ordinary serial journal lock, signed custody-only import if the database is
absent, and real WriteAhead cutover. It never enters the delivery CLI, initializes
a worker route, creates a normal cloud-fence/reconciled receipt or executes an
external action. Existing local state is checked, not silently replaced.

The result uses COLLEGIUM_MIGRATION_RESULT and reports the original migration ID,
duplicate/checkpoint status, external_effects_reconciled=false and
delivery_resume_requires_reconciliation=true. Successful predecessor runs may be
imported only in this separately native-checked custody mode; ordinary recovery
still requires its existing closed-recoverable origin contract. Cold repetition
in a new native run imports the real committed checkpoint and returns the same
migration ID without another checkpoint. The original uncertain attempt remains
unaccounted until genuine normal external reconciliation; metadata migration is
never permission to clear that fence. The source route is not installed yet.


DEV successor recovery now performs normal external reconciliation before
accounting for predecessor attempts. It authenticates the complete current native
source journal, including the reviewed migration chain and expected authority
project. Cold restore keeps normal MAC/profile/artifact checks and performs real
worker/broker/continuation/Jira observations; the history option does not skip
those checks. Current recovery requires its genuine active native person/run.

After a full successful observation pass, the controller records the observation
and predecessor identities, checkpoints them with real WriteAhead and verifies
native readback. Only then does it create typed ancestor recovery receipts. Each
receipt binds its producer/attempts, migration/capture, observation digest and real
committed checkpoint marker. The ordinary cloud replay fence validates these
receipts; custody-only receipts remain false/unusable. Exact native metadata-only
migration attempts are identified by their typed event and code references from
the authenticated source history, never an arbitrary earlier-version whitelist.
Existing valid recovery receipts remain unchanged.

Repeat re-observes safely and reuses a matching committed observation without
another checkpoint. In-memory comparison may normalize only exact import,
commit and acknowledged tick metadata; live counters are never reset. Unknown,
contradictory or incomplete local/native custody remains held. Recovery of local
observations that were never durably checkpointed needs further combined proof;
this increment does not claim complete interruption coverage.

The local cases cover warm and cold successor recovery, a real dispatch-guard
refusal with authoritative agent/session GETs, normal fence blocked before and
accepted after actual reconciliation, unchanged unknown command state, repeat
without a checkpoint, and a changed native agent that prevents any receipt or
checkpoint. They do not yet cover the full consumed worker/GitHub/Jira cutover.
The DEV-only recovery module is omitted only from unreachable non-aggregate PROD
code; the existing full legacy catalogue/modules and every retained generation
remain present. This unpublished source chain is not installed acceptance.

A consumed worker can now survive an accepted prompt whose response was lost:
the combined local case performs a real authority/source cutover, cold-opens the
journal, joins the stored native prompt trace to the original turn and completes
normal ancestor reconciliation. The original job/first-prompt claims are retained.
Before checkpointing the observation, DEV recovery also re-reads known launches
through a GET-only adapter, checking frozen worker binding, immutable request,
agent/session identity and the turn's prompt trace. This makes the proof stable
across a repeat even though the lower recovery API reports only newly repaired
launches. A changed native turn trace blocks reuse without another checkpoint or
receipt; a successful repeat preserves the existing checkpoint and receipts.
This is source-level fixture evidence, not installed DEV acceptance or proof of
all uncheckpointed observations/continuations. The latest candidate includes this
module and preserves the reviewed historical runtime files; it is not deployed.

A local observation written before an interrupted checkpoint is now handled
separately from a native-committed observation. DEV recovery rechecks the exact
known worker through the read-only adapter, permits only its ordered recovery
events and expected state/version transition, and compares every other journal
row against the authenticated native snapshot. Normalization uses a memory copy;
the live journal, counters, original claims and request identities are preserved.
An uncommitted observation must match fresh native facts before any checkpoint or
ancestor receipt. A new approved manual reconcile run may add its genuinely
interrupted predecessor to those facts; it cannot substitute arbitrary old code
or an unproven external action. Uncommitted markers never enter the duplicate/
receipt shortcut. Cold import continues using its original full signed/native
validation and ordinary reconciliation. The local interruption case resumes
through a real checkpoint/readback, accounts for all three predecessor attempts
and repeats without another prompt or checkpoint. Other partial observation tails
and all consumed GitHub/Jira handoff cases still need their own combined proof.

Normal DEV ancestor recovery now revalidates completed broker writes as well as
pending ones. A broker_done row supplies the original action identity/result; it
cannot replace native helper code/wire/receipt verification. Completed Jira
exports use their original consumed SDK receipt and read-only issue/parent
readback from the frozen policy and graph. The combined local cases complete a
commit/PR and an epic/child export admitted through the normal engine before source/authority cutover,
then repeat normal recovery without another helper write or Jira issue. This is
local native/API fixture evidence, not installed acceptance.

Recovery-store registration and SDK configuration retain their existing pin
formats. When their digests differ, preflight requires the same automation/owner
and validates both exact projections against the same current paused DEV store
code and scope. The native projection still pins limits; changing those limits
is refused even if the SDK projection alone would stay unchanged. No arbitrary
second digest, old-code whitelist or new store binding is accepted.

Memory-only journal comparison preserves sqlite_sequence row ordering when an
epic also has an autoincrement ticket queue. It updates the comparison's existing
events counter rather than deleting/reinserting its row; full original dump hashes
and all other counters stay checked. The comparison helper refuses file-backed
databases and never updates the live journal.


## Detailed runtime module guarantees

These existing explanations are retained here to keep new compiled archives within
the unchanged native size bounds. Each module keeps its leading guarantee; executable
statements are unchanged by this documentation relocation. Retained generations remain
byte-identical.

### scripts/aggregate/commands.py

Deterministic typed-command preparation, not a native authorization endpoint.

The caller authenticates source scopes/evidence and provides the verified current
checkpoint. Returned bytes are prepared artifacts only; no external effect is
permitted until the adapter verifies the exact successful native producer and
its committed state. Unknown responses observe the original request/run.


### scripts/aggregate/origin.py

Read-only source-intent validation; not a native grant or persistence adapter.

The compiled snapshot reader must verify fixed helper/code/native committed-state
provenance before returning its SQLite bytes. That reader and real authority-key
visibility are separate deployment obligations, not proven by a test callback.


### scripts/aggregate/ledger.py

Local accounting core; native custody/authentication/enforcement are not deployed.

The native adapter must derive canonical scopes, authenticate job/action and
settlement evidence, then publish prepared state by CAS before any external
submission. Required native quality/writer gates remain independent obligations.


### scripts/aggregate/native_reply.py

Read exact retained replies through the caller's own native Viewer access.

No authority secret is copied. TLS native archive/approved successful producer
authenticates these bytes; structural frame parsing alone never authenticates
anything. Observation is not first consumption, an ACK or permission to submit.


### scripts/aggregate/bindings.py

Explicit project-variable trust anchor, pinned before a controller uses it.

The variable is owned/configured outside script code, not supplied by a task.
This breaks embedded source/authority hash cycles without ignoring code files.
No native grant or external action is authorized by reading or pinning it.


### scripts/aggregate/receipts.py

Current-state retention of unresolved submit receipts, not native authority.

The native adapter must commit this canonical registry together with its matching
checkpoint and authenticate the predecessor's successful native commit first.
Historical archive retention is insufficient for unresolved effects.


### scripts/aggregate/custody.py

Bounded signed canonical snapshots and cold local-cache restore.

A valid MAC is necessary, not sufficient, for a native grant: the adapter must
also verify committed platform state/producer, current owner attempt and code.
There is no native write, queue submission or network access in this module.


### scripts/aggregate/unsubmitted.py

Permanent source retirement of positively unsubmitted RPC requests only.

State0 precedes the persisted preparation that permits POST. State1/known IDs
are never retired here. Existing v2 tables require explicit schema migration;
no old observed or uncertain request is silently changed or deleted.


### scripts/aggregate/outbox.py

Bounded first-result retention. ACK provenance belongs to the source adapter.

Private preparation only: neither an outbox entry nor a locally valid MAC grants
an external effect. The consumer must verify the exact native committed producer.


### scripts/aggregate/settlements.py

Positive settlement facts from a verified source journal and exact DEV turn.

No caller-provided usage, failed run, timeout or provider 404 proves absence.
These checks authorize local preparation only; native committed grants are separate.


### scripts/aggregate/client_rpc.py

One fixed native POST after signed source preparation; never automatic replay.

The caller supplies its own access, not an authority key. No POST response is
permission for an external effect; exact committed reply observation is separate.


### scripts/aggregate/actor.py

One serialized native command preparation. Results are not native grants.

The native entry must supply the fixed runtime state folder and compiled source
snapshot reader. A consumer waits for actual successful commit/archive readback.


### scripts/aggregate/worker_http.py

Opt-in worker HTTP boundary. Not installed until explicit aggregate cutover.

Admission and acknowledged SUBMIT must precede dispatch. This adapter does not
run a second controller or turn an uncertain first use into a new submission.


### scripts/aggregate/admission.py

Bounded source admission ticks: reserve -> prepare job -> submit -> ACK.

Each tick sends at most one manual RPC. An unknown RPC remains the same request;
no background loop, replacement request, grant consumption or paid worker here.


### scripts/aggregate/state_file.py

One atomic local state file; platform commit proof remains mandatory.

Binary framing avoids re-escaping the already canonical checkpoint JSON. Only
this bounded file belongs in the native state folder; staging stays outside it.



### scripts/aggregate/sources.py

Viewer-only capture from compiled DEV checkpoint stores, never a grant.

A pinned successful native producer authenticates the archive; no host secret,
arbitrary path, SQL or caller-provided archive can substitute for this capture.



### scripts/aggregate/consumption.py

One-time source claim of a current permit; effect adapters must enforce it.

No external API is called here. Claimed is local first-use evidence, not an
installed effect boundary or an unrestricted worker/session/turn capability.

### src/collegium_pipeline/epic_templates.py

Trusted installed templates and immutable per-root epic profile derivation.

Templates come from installed bundle files, never an intake event or a journal
profile blob. The origin stored in a journal/checkpoint is only a lookup key:
the complete configuration is reconstructed from those trusted template bytes.

### src/collegium_pipeline/platform.py

Collegium's verified session API; observation does not imply quality acceptance.

Contract source: services/acp-mcp/src/lap/sessions.py, read 2026-11-27.
No automatic retry creates another session after an ambiguous response.


### src/collegium_pipeline/namespace_client.py

Signed graph-cache transfers, separate from repository writes.

Cache replay restores identical content-addressed bytes; it never replays a
commit/PR or relabels one as unstarted.


### src/collegium_pipeline/delivery.py:finalize

Collect an existing final review and CI after dispatch time expires.

        No new jobs, repository writes, budget changes or retries are authorized.
        The caller retains the normal lock, fence and write-ahead checkpoints.


### src/collegium_pipeline/delivery.py:_retry_validation

Explicitly reject a terminal legacy receipt hidden by Claude's output preview.

        The candidate, admission, configuration and old packet remain immutable. A
        fresh bounded validation attempt is permitted only after this exact failure.


### src/collegium_pipeline/delivery.py:reconfigure_validation

Explicit operator correction after a definitively completed invalid validation.

        Preserve the admission, PR, candidate and old packet. Only validation argv and
        its token allowance may change; uncertain launches can never enter this path.
        The caller holds serial_lock, and supplies the new, validated configuration.


### src/collegium_pipeline/recovery.py:store_binding_matches

Accept only the exact reviewed retention fix under an existing v1 store pin.

    Owner, target, permissions and every other byte stay pinned. Frozen admissions
    can read their existing store without changing configuration or checkpoint IDs.

### scripts/aggregate/native_reply.py:read

GET-only observation of one exact current retained result; no raw-byte input.

    Unknown, missing, failed and changed evidence all remain HOLD. Callers must
    durably record observation before any ACK and separately enforce one-time
    consumption/current ledger constraints before any external effect.


### scripts/aggregate/native_reply.py:confirm_ack

Current approved archive proves removal AFTER our durable prior observation.

    This is exact ACK-effect evidence, NOT evidence an external effect ran. Under
    the pinned entry only authenticated ACK removes a retained result; the source
    keeps its unique root hold until this completes. No new request may be issued
    on that root meanwhile. Original observed version and intent come from the
    source journal, never task data. Missing/empty history is not confirmation.


### scripts/aggregate/native_reply.py:terminal_ack_not_applied

Positive terminal-run + exact current retained-reply proof, GET-only.

    A timeout, missing run, queued/running run or unknown identity is not proof.
    Native item/run facts are checked separately from the current archive's
    successful producer; a failed ACK attempt never proves a paid effect absent.


### scripts/aggregate/client_ack.py:rearm

Retire a proven terminal/non-applied ACK before a new single preparation.

    This does not retry the old POST. The native run must already be known and
    terminal, with the original reply still retained. Unknown submissions and
    bare HTTP errors cannot use this route. Source state/event is checkpointed
    before the separate prepare call can yield a fresh POST payload.


### scripts/aggregate/client_rpc.py:submit

Send command/ACK once; all uncertainty stays observation-only.

    Bare HTTP errors are not non-enqueue evidence, even when the status is4xx.
    Do not copy raw errors/response bodies/headers into the journal or output.
    A queued item's future run can be resolved by existing observation adapters.


### scripts/aggregate/client_hold.py:observe

Fetch with own access and durably retain the first exact observed reply.

        Does not release the command hold, consume a permit or send an ACK. A
        future compiled ACK adapter must authenticate this source checkpoint.
        Task data cannot supply a purported verified result to this method.


### scripts/aggregate/bindings.py:capture_upgrade

Capture whole state through Viewer access, without the authority's key.

    A stable capture is only evidence to prepare a reviewed transition. It does
    not fence a later writer, drain the queue, approve new code, rotate policy,
    release a reservation or authorize another submission.


### scripts/aggregate/bindings.py:migration_restore_checked

Authorize custody-only staging, without claiming external reconciliation.

    Call only after the normal signed checkpoint/artifact/profile checks. This
    adds exact current native custody and manual-person checks; it never imports
    a database or creates a normal reconciled receipt by itself.


### scripts/aggregate/job_settlement.py:settle_ready

Progress one available settlement, keeping independent running jobs viable.

    Observation-only uncertainty retains its native reservation. It cannot free
    capacity or masquerade as zero usage; other admissions still face ledger caps.

### src/collegium_pipeline/epic_namespace.py

Standalone namespace contract and bounded, authenticated graph-context cache.

Each helper has one immutable role/ceiling. A context reference is a binding,
never a grant: only a domain-separated signed request from the current native
owner can populate its cache or authorize a repository action.


### src/collegium_pipeline/cloud_hooks.py:cloud_fence

Fence earlier native runs until adopted receipts or recovery prove safety.

    Native history outlives attempt snapshots; lost receipts cannot authorize replay.

### scripts/aggregate/bindings.py:source_event_history

Authenticate an old source fact inside the captured native event prefix.

    This is read-only provenance, never permission to execute the old source.
    Current-source facts retain the caller's ordinary current-code/run checks.

## Cache-transfer recovery runtime explanations

The following existing runtime explanations are retained here verbatim to keep
the source archive within the unchanged native code.files ceiling. Executable
AST equality is checked separately from the cache-transfer implementation.

### `src/collegium_pipeline/aggregate_recovery.py:module`

```text
DEV-only successor recovery: real observations precede ancestor accounting.
```

### `src/collegium_pipeline/aggregate_recovery.py:metadata_origin_event`

```text
Select intake metadata after native custody has already been checked.
```

### `src/collegium_pipeline/aggregate_recovery.py:_memory_matches`

```text
Normalize only verified recovery metadata in a memory copy.
```

### `src/collegium_pipeline/aggregate_recovery.py:_read_helper_tails`

```text
Verify original read/cache helper receipts without dispatching another helper.
```

### `src/collegium_pipeline/aggregate_recovery.py:_checkpoint_ancestors`

```text
Account exact native checkpoint producers, never a code-version allowlist.
```

### `src/collegium_pipeline/aggregate_recovery.py:_restore_receipt_commits`

```text
Restore only an ACK whose original observation is in an approved captured head.
```

### `src/collegium_pipeline/aggregate_recovery.py:_worker_observations`

```text
Re-read known launches as well as newly recovered ones; never dispatch.
```

### `src/collegium_pipeline/aggregate_recovery.py:_projection_history`

```text
Keep a proven historical transition separate from the issue's current status.
```

### `src/collegium_pipeline/aggregate_recovery.py:_completed_broker_observations`

```text
Revalidate completed writes; broker_done alone is not fresh native proof.
```

### `src/collegium_pipeline/aggregate_recovery.py:_observation_digest`

```text
Keep live Jira timestamps/status separate from proven transition identity.
```

### `src/collegium_pipeline/cloud_hooks.py:module`

```text
Authenticated cloud runtime hooks.
```

### `src/collegium_pipeline/cloud_hooks.py:verify_control`

```text
Authenticate with the controller's key; inspect only pinned, read-only metadata.
```

### `src/collegium_pipeline/cloud_hooks.py:no_dispatch_accounted`

```text
Skip harmless failures without hiding any older uncertain external effects.
```

### `src/collegium_pipeline/cloud_hooks.py:save_no_dispatch`

```text
A harmless rejected attempt never anchors or clears older ambiguity.
```

### `src/collegium_pipeline/cloud_hooks.py:cloud_fence`

```text
Fence earlier native runs until adopted receipts or recovery prove safety.
```

### `src/collegium_pipeline/cloud_hooks.py:state_probe`

```text
Bounded diagnostic namespace only: no agent, broker or repository mutations.
```

### `src/collegium_pipeline/cloud_hooks.py:github_recovery_probe`

```text
Fixed App-backed fixture; drop a real mutation reply before its journal receipt.
```

### `src/collegium_pipeline/cloud_hooks.py:recovery_probe`

```text
One fixed private-Claude diagnostic, in a separate journal; no GitHub mutations.
```

### `src/collegium_pipeline/delivery.py:module`

```text
Resumable single-task delivery and bounded CI repair; never merges.
```

### `src/collegium_pipeline/delivery.py:task_pr_description`

```text
Creation-time evidence only; never publish requirements or worker logs.
```

### `src/collegium_pipeline/delivery.py:EvidenceOnly`

```text
Permit observations, never dispatch, abort, or repository mutations.
```

### `src/collegium_pipeline/delivery.py:finalize`

```text
Collect an existing final review and CI after dispatch time expires.
```

### `src/collegium_pipeline/delivery.py:_retry_validation`

```text
Explicitly reject a terminal legacy receipt hidden by Claude's output preview.
```

### `src/collegium_pipeline/delivery.py:reconfigure_validation`

```text
Explicit operator correction after a definitively completed invalid validation.
```

### `src/collegium_pipeline/delivery.py:account_usage`

```text
Apply persisted discarded-turn usage to the delivery's token budget.
```

### `src/collegium_pipeline/delivery.py:retry_external_checks`

```text
Re-observe a permission-bound gate on the original reviewed candidate.
```

### `src/collegium_pipeline/delivery.py:retry_failed_execution`

```text
Owner resume may retry only a terminal, unpublished empty implementation.
```

### `src/collegium_pipeline/delivery.py:graph_base_observation`

```text
Use a live ref only for the canonical graph-authorized refreshed child.
```

## Native state producer after checkpoint reads

A logical checkpoint and a native state version have different producers. Reading
an existing checkpoint leaves its digest and contents unchanged. The executor
still exports the resulting state folder, and a successful platform commit names
that read attempt as the producer of the new native state version.

This follows the executor contract, rather than an assumption that a script's
read-only command creates no state version:

- [Aranarium ADR 0002](https://github.com/airslate-common/aranarium/blob/758efaf93966e849ce2cdc7a38cd1ba1d6b09c87/docs/decisions/0002-running-code-without-a-harness.md)
  specifies a state export after a command that ran.
- [The executor's completion path](https://github.com/airslate-common/aranarium/blob/758efaf93966e849ce2cdc7a38cd1ba1d6b09c87/internal/nodeagent/job.go#L705)
  calls `writeState` after the command; it does not compare the state contents
  against the starting version to suppress unchanged exports.
- [Platform state commits](https://github.com/airslate-common/litellm-acp-platform/blob/57fa0408a9860ef25c448ea969f78c24149f113d/services/litellm-acp/src/db/automations/state_versions.rs#L166)
  make the attempt's written version current. The current version identifies its
  producer with `written_by_attempt`.

Consequently, a successful full download with more than 32 helper calls does not
by itself age the current native producer out of the last 32 runs. The current
producer advances with the committed exports. Verification continues to require
its actual run, attempt, owner, approved code, terminal success and stable native
version; a read receipt grants no external write or paid dispatch authority.

`test_checkpoint_reads_export_a_recent_producer_without_changing_checkpoint`
executes the signed checkpoint SDK and store handler through more than 32 read
calls. Its platform fixture models the export/commit contract above. The original
logical checkpoint remains byte-identical, its initial producer leaves recent
history, and metadata verification resolves the current read-export producer
without another helper run. This is contract-level evidence, not a live deployed
executor check or a test of a 5 MB archive.

State export failure is a separate condition. An executor can report a successful
command while its state upload failed; the [platform outcome mapping](https://github.com/airslate-common/litellm-acp-platform/blob/57fa0408a9860ef25c448ea969f78c24149f113d/services/litellm-acp/src/automations/script/outcome.rs#L16)
does not turn that command into a committed state version. If all recent exports
failed, the metadata verifier may refuse to resolve an older producer. Such a
refusal must remain visible, and does not permit a replacement effect. Confirm
normal exports on the installed executor before recording native acceptance;
current source revisions alone do not identify its deployed version.

A read-only DEV API inspection on LAP 0.305 also found a retained committed
version produced by a successful historical `head` run of the recovery-store
helper (`code_ref: v3`). Its `written_by_attempt` exactly matches that run's
terminal attempt. This corroborates read-export behavior on an executed helper;
it does not establish a new full-size recovery run or identify the current
executor's deployed source revision.

## Native read decoder runtime explanations

These two existing explanations are retained verbatim outside the bounded runtime.
Executable AST equality was checked for this prose-only relocation.

### `src/collegium_pipeline/aggregate_recovery_reads.py:module`

```text
DEV recovery of typed native reads and immutable cache receipts; no dispatch grants.
```

### `src/collegium_pipeline/aggregate_recovery_reads.py:completed_integration`

```text
Bind the full cached result to its original signed read and native write.
```


### Queued read recovery and runtime explanations

Recovery resolves a saved queue item using bounded GET-only metadata from its
original helper candidates. It verifies the native run and original item IDs,
request, helper code and scope before accepting the actual queued receipt.
The derived run ID is only a verifier argument: no started event is inserted.
Already saved run IDs retain their direct lookup path. Cache transfers retain
their signed immutable bytes and original HTTP authorization boundary.

The following existing internal docstrings are retained verbatim outside the
bounded carrier (blank-line indentation normalized); runtime code does not inspect
them. Provisioned target-helper
source is preserved byte for byte. Platform size limits are unchanged.

`src/collegium_pipeline/store.py`

```text
Durable local prototype journal. This is not the PostgreSQL production store.
```

`src/collegium_pipeline/store.py::admit`

```text
Freeze settings against the canonical ID before inserting any run row.

        A trusted caller may derive settings from that ID inside the admission
        transaction. Repeated intake derives against the existing ID and must
        reproduce its frozen digest; it never reallocates or rewrites a run.

```

`src/collegium_pipeline/store.py::record`

```text
Coordinator-owned observation; never used to bypass stage transitions.
```

`src/collegium_pipeline/store.py::recheck_result`

```text
Re-observe a finished rejected result; never start a replacement agent.
```

`src/collegium_pipeline/store.py::advance`

```text
Only a coordinator that has validated evidence calls this internal method.
```

`src/collegium_pipeline/recovery.py`

```text
Independent write-ahead checkpoints and conservative external reconciliation.
```

`src/collegium_pipeline/recovery.py::store_binding_matches`

```text
Accept only the exact reviewed retention fix under an existing v1 store pin.
```

`src/collegium_pipeline/recovery.py::recovery_profiles`

```text
Index only installed configurations and their intended execution variants.
```

`src/collegium_pipeline/recovery.py::adopt_pending_head`

```text
Adopt only our exact committed upload whose actual effect was never called.
```

`src/collegium_pipeline/recovery.py::reconcile_workers`

```text
Observe identities only. No new session, prompt or quality acceptance.
```

`src/collegium_pipeline/recovery.py::checkpoint_origin_checked`

```text
Verify the checkpoint's native producer.
```

`src/collegium_pipeline/recovery.py::restore_checkpoint`

```text
Verify a lost attempt independently, reconcile in staging, then atomically import.
```

`src/collegium_pipeline/recovery.py::reconcile_existing`

```text
Reconcile an adopted journal; return None when only a lost snapshot can help.
```

`src/collegium_pipeline/delivery_workers.py`

```text
Native read-only repository workers; the coordinator alone publishes changes.
```

`src/collegium_pipeline/delivery_workers.py::parse_result`

```text
Accept one complete final envelope, retaining all revision checks downstream.
```

`src/collegium_pipeline/delivery_workers.py::unaccepted_usage`

```text
Return the first terminal usage record for each discarded native turn.
```

`src/collegium_pipeline/delivery_workers.py::execute_packet`

```text
Shared immutable launch/observation contract; caller constructs the stage packet.
```

`src/collegium_pipeline/delivery_workers.py::drain`

```text
Observe only confirmed turns; discard stale results and never dispatch/abort.
```

`src/collegium_pipeline/platform.py`

```text
Collegium's verified session API; observation does not imply quality acceptance.
```

`src/collegium_pipeline/platform.py::agent_digest`

```text
Pin configuration and ownership, excluding usage and source revision labels.
```

`src/collegium_pipeline/platform.py::confirmed_pending_launch`

```text
Return the pending intent's exact session and turn if already launched.
```

`src/collegium_pipeline/platform.py::scope_turn_observation`

```text
Select one completed execution from authenticated cumulative session events.
```

`src/collegium_pipeline/platform.py::resume_dispatch`

```text
Only the recorded session and idempotency key may be continued.
```

`src/collegium_pipeline/epic_templates.py`

```text
Trusted installed templates and immutable per-root epic profile derivation.
```

`src/collegium_pipeline/epic_templates.py::validate_membership`

```text
Check root, complete child map and every same-profile worker before effects.
```

`src/collegium_pipeline/epic_templates.py::Registry`

```text
Static profiles plus exact trusted templates; derived profiles are not inputs.
```

`src/collegium_pipeline/epic_templates.py::admit`

```text
Allocate and bind the complete graph atomically, before any write effect.
```

`src/collegium_pipeline/capacity.py`

```text
Durable shared ticket capacity under the existing single fenced dispatcher.
```

`src/collegium_pipeline/capacity.py::snapshot`

```text
Bounded ownership diagnostics without task text, files or credentials.
```

`src/collegium_pipeline/capacity.py::park`

```text
Keep exact ownership while an authenticated stopped graph yields compute.
```

`src/collegium_pipeline/capacity.py::revalidate`

```text
Keep the same claim/queue identity while a refreshed PR gets fresh quality.
```

`src/collegium_pipeline/jira_projection_apply.py`

```text
Checkpointed Jira transitions. Recovery observes; it never resends a write.
```

`src/collegium_pipeline/jira_projection_apply.py::reconcile`

```text
Only GET metadata. An at-target observation does not attribute causality.
```

`src/collegium_pipeline/jira_projection_apply.py::terminal_target`

```text
Verify the configured PR-only target from fresh GitHub observations.
```

`src/collegium_pipeline/jira_projection_apply.py::prepare`

```text
Fresh read-only validation shared by legacy and metered transition writers.
```

`src/collegium_pipeline/epic_final_pr.py`

```text
Durable final epic publication, following accepted combined integration.
```

`src/collegium_pipeline/epic_final_pr.py::FinalAuthority`

```text
Canonical root accounting for one exact derived final-publication role.
```

`src/collegium_pipeline/epic_final_pr.py::hold_changed_target`

```text
Expose a frozen-target mismatch without granting target-refresh authority.
```

`src/collegium_pipeline/epic_final_pr.py::publish`

```text
All publication entry points share readiness and target-drift handling.
```


### Jira export completion recovery

Warm recovery checks original Jira response/readback proofs and native-prefix
operations before accepting verified issue/link mappings. Only the comparison
copy restores the previous document for custody comparison; the real journal
retains its completion state. Unknown outcomes never authorize another create.

The following internal explanations are retained outside the bounded carrier
(blank-line indentation normalized). Executable AST is unchanged for these prose
relocations; provisioned helper source, size limits and codecs stay unchanged.

`src/collegium_pipeline/epic_integration.py`

```text
Checkpointed native epic actions through a separately pinned integration App role.
```

`src/collegium_pipeline/epic_integration.py::reconcile`

```text
Use only the typed observation path, including during automatic recovery.
```

`src/collegium_pipeline/epic_integration.py::prepare_context`

```text
Complete cache transfer before preparing any uncertain Git effect.
```

`src/collegium_pipeline/epic_integration.py::synchronize`

```text
Restore accepted results before evaluating a moved integration ref.
```

`src/collegium_pipeline/epic_profile.py`

```text
Installed epic integration policy, independent of fixed service fixtures.
```

`src/collegium_pipeline/epic_profile.py::publication_config`

```text
Use one exact derived final-helper profile for execution and recovery.
```

`src/collegium_pipeline/epic_profile.py::recovery_base_compatible`

```text
Only exact registry profiles may cross the explicitly paired base refs.
```

`src/collegium_pipeline/epic_profile.py::reconcile_publication`

```text
Recover a final branch/PR using the frozen epic target, never mutate.
```

`src/collegium_pipeline/native_broker.py`

```text
GitHub App brokerage through a pinned, manual-only Collegium script executor.
```

`src/collegium_pipeline/native_broker.py::commit_digest`

```text
Reconstruct the committed additions/deletions from the original native wire.
```

`src/collegium_pipeline/native_broker.py::binding_matches`

```text
Allow only the exact draft-only correction under its original frozen pin.
```

`src/collegium_pipeline/broker.py`

```text
Coordinator-only GitHub writes with durable intent and expected-head updates.
```

`src/collegium_pipeline/broker.py::GithubApp`

```text
No gh/PAT fallback for writes. Token stays in a private transport header.
```

`src/collegium_pipeline/broker.py::commit_evidence`

```text
Complete, exact-commit CI evidence shared by ticket and epic acceptance.
```

`src/collegium_pipeline/jira_epics.py`

```text
Read-only paginated Jira epic intake through Collegium's pinned MCP stub.
```

`src/collegium_pipeline/jira_epics.py::JiraIntakeError`

```text
Expected source-data gap, safe to show without exporting requirements.
```

`src/collegium_pipeline/jira_epics.py::read_graph_binding`

```text
Fetch graph plus the same response's canonical key and immutable epic ID.
```

`src/collegium_pipeline/integration_refusals.py`

```text
Read-only proof of a pinned executor's pre-write integration refusal.
```

`src/collegium_pipeline/integration_refusals.py::reconcile`

```text
Never infer no effect from an ordinary HTTP 400 or a missing Git marker.
```

`src/collegium_pipeline/integration_refusals.py::reconcile_requests`

```text
Only a pinned typed receipt for the latest exact attempt proves no effect.
```

`src/collegium_pipeline/namespace_client.py`

```text
Signed graph-cache transfers, separate from repository writes.
```

`src/collegium_pipeline/namespace_client.py::recovery_request`

```text
Validate the frozen context observation request.
```

`src/collegium_pipeline/namespace_client.py::reconcile`

```text
Observe accepted cache bytes without repository writes.
```

`src/collegium_pipeline/investigations.py`

```text
Versioned read-only investigation, bounded research and independent decision review.
```

`src/collegium_pipeline/investigations.py::retry_payload`

```text
Explicitly retry only a known invalid terminal payload; never an unknown launch.
```

`src/collegium_pipeline/adapters.py`

```text
Real read adapters. Credentials are resolved by installed authenticated clients.
```

`src/collegium_pipeline/adapters.py::jira_snapshot`

```text
Normalize an exported Jira REST issue; this does not claim a live connection.
```

`src/collegium_pipeline/service_test.py`

```text
Strict red-before-repair evidence for the explicitly authorized CI diagnostic.
```

`src/collegium_pipeline/service_test.py::failure_evidence`

```text
Read-only gh diagnostics; all writes still use the separate native App broker.
```

`src/collegium_pipeline/epic_service.py`

```text
Fixed installed-bundle diagnostic; production epic authority remains disabled.
```

`src/collegium_pipeline/epic_service.py::retry_locked_dependencies`

```text
Revalidate the same service commits after correcting locked dependency setup.
```

`src/collegium_pipeline/cloud_service.py`

```text
Native fixed service runner shared by legacy and working-profile diagnostics.
```

`src/collegium_pipeline/cloud_service.py::_cloud_service`

```text
Manual, fixed one-file diagnostic; the same Delivery engine runs in Collegium.
```

`src/collegium_pipeline/investigation_cloud.py`

```text
Manual, read-only cloud investigation lane with independent signed recovery.
```

`src/collegium_pipeline/investigation_cloud.py::LostResearchReply`

```text
Fixed service cut: the second real prompt succeeds, but its reply is withheld.
```

`src/collegium_pipeline/service_quality.py`

```text
Opt-in DEV service validation; legacy admissions keep their original commands.
```

`src/collegium_pipeline/service_quality.py::artifact_profile`

```text
New admissions only; historical working-quality settings remain identical.
```


### Historical source writer revisions

An original Jira refusal inside the authenticated captured prefix retains its
own native writer identity. Its terminal run may precede the capture producer
revision. Recovery checks that original version and exact files/scope against
the original source pin; it cannot exceed the capture revision. The capture
producer itself still requires its exact recorded provenance.

The following existing internal explanations are retained outside the bounded
aggregate carrier (blank-line indentation normalized). The prose relocation
preserves executable AST; no platform size limit or decoder bound is changed.

`scripts/aggregate/bindings.py::pin`

```text
One fixed trust anchor per canonical journal; changes need migration.
```

`scripts/aggregate/bindings.py::durable_tick`

```text
Use the existing native WriteAhead, never a private SDK persistence loop.
```

`scripts/aggregate/bindings.py::_store_profile_matches`

```text
Map native/archive and RPC pins only through the same actual store code.
```

`scripts/aggregate/bindings.py::preflight`

```text
GET-only registration/capability snapshot, never a native grant.
```

`scripts/aggregate/bindings.py::capture_upgrade`

```text
Capture whole state through Viewer access, without the authority's key.
```

`scripts/aggregate/bindings.py::capture_client_upgrade`

```text
Bind old client custody to an already committed reviewed authority upgrade.

    This is read-only preparation, not a journal rebind, ACK, claim or grant.
    Original request documents and all other journal contents stay untouched.

```

`scripts/aggregate/bindings.py::record_request_binding`

```text
Record new request custody inside its original creation transaction.
```

`scripts/aggregate/bindings.py::binding_for_request`

```text
Read exact issued custody; historical anchor changes still require migration.
```

`scripts/aggregate/bindings.py::binding_for_phase`

```text
Validate the original phase even when no client request exists yet.
```

`scripts/aggregate/bindings.py::record_phase_binding`

```text
Persist phase custody in its creation transaction, before the first tick.
```

`scripts/aggregate/bindings.py::binding_for_root`

```text
Keep the registered root's original reservation anchor, never rebase it.
```

`scripts/aggregate/bindings.py::capture_source_upgrade`

```text
Capture the original source code, writer and complete committed journal.
```

`scripts/aggregate/bindings.py::source_upgrade_checked`

```text
A registry predecessor is explicit bounded evidence, never grant authority.
```

`scripts/aggregate/bindings.py::_reviewed_source_upgrade`

```text
Read compiled transition custody and its authenticated current source journal.
```

`scripts/aggregate/bindings.py::reviewed_source_upgrade`

```text
Verify exact original custody; this public preflight does not migrate.
```

`scripts/aggregate/bindings.py::_migration_maps`

```text
Only add origin metadata. No original wire, root, receipt or state is rewritten.
```

`scripts/aggregate/bindings.py::_comparison_event_sequence`

```text
Keep SQLite row ordering while restoring a counter in a memory comparison.
```

`scripts/aggregate/bindings.py::_migration_original`

```text
Undo only this metadata transition in a memory copy; prove the complete original.
```

`scripts/aggregate/bindings.py::migrate_client_binding`

```text
Authenticated metadata cutover with the existing real native WriteAhead fence.

    The public DEV entry supplies the exact native-person migration event.
    No command, worker, grant, claim, ACK, commit or PR is submitted here.

```

`scripts/aggregate/bindings.py::client_history_checked`

```text
Validate complete captured history against the current compiled registration.
```

`scripts/aggregate/bindings.py::_authorize_client_history`

```text
Authenticate committed source history before enabling any historical reader.
```

`scripts/aggregate/bindings.py::ack_submission_target`

```text
Resolve one persisted ACK's target, not its request's original issuer.
```

`scripts/aggregate/bindings.py::reader_history`

```text
Cold evidence readers use the same committed-history gate as live clients.
```

`scripts/aggregate/bindings.py::native_client_history`

```text
Use only the current native authority and compiled source transition.
```

`scripts/aggregate/bindings.py::barrier_binding`

```text
A permanent barrier belongs to its own birth, not the associated permit.
```

`scripts/aggregate/bindings.py::source_event_history`

```text
Authenticate an old source fact inside the captured native event prefix.
```

`scripts/aggregate/bindings.py::_migration_import_witness`

```text
Normalize only exact signed-import markers, in memory, never live counters.
```

`scripts/aggregate/bindings.py::migration_restore_checked`

```text
Authorize custody-only staging, without claiming external reconciliation.
```

`scripts/aggregate/bindings.py::migration_import_checked`

```text
The signed importer, not an event flag, supplies its validated snapshot.
```


## Original migration capture after read-command exports

A later native export can still contain the exact captured logical checkpoint.
Migration authenticates the current archive, its current native producer and
code, then compares the logical store receipt and every captured journal custody
field. Only `version`, `producer_run` and `producer_attempt` may advance between
the original capture and this current read. Versions cannot move backwards; at
the same version the complete original store receipt must still match.

The checkpoint digest, original checkpoint source identity, store/owner, code
reference, authentication fields, grant flag, journal bytes and logical witness,
event prefix and original binding are preserved. The initial checkpoint producer
is reverified against its exact captured native run/code/attempts. A newer native
state producer never substitutes for that original logical checkpoint producer.
Concurrent movement during the current archive observation still fails closed
through the existing `require_current` and final store-head checks.

The public migration fixture now exports a native state version after each
executed signed store command, including head/read. Its metadata and archive GETs
read the actual fixture store files rather than executing hidden RPC reads.
Cold migration commits one metadata transition; warm repeat and a new native
session retain its migration ID and committed checkpoint. This is component/service
fixture evidence; deployed native acceptance remains separate.


## Direct mutation receipts before the next checkpoint

A native helper can return its run ID immediately, without a queue item. The
source has already committed the exact RPC intent, approved helper code reference
and wire digest before that POST. If checkpointing the returned run receipt fails,
warm recovery verifies the saved run directly against that committed intent.
The original helper owner/scope/code and request bytes must still match.

A committed queue receipt remains mandatory evidence when one exists, including
both native item IDs and the original intent-before-queue ordering. Recovery
never invents a queue event for a direct run. This metadata verification does not
prove completion or authorize a write: ordinary original-effect reconciliation
still performs its causal result/grant checks before settlement.


## Pending legacy receipts in a mixed journal

Legacy receipt metadata is admitted only under its own frozen non-aggregate
profile. Its full original broker intent and operation must already be in the
authenticated native prefix. Original helper request, code, scope and real
receipt-event ordering are checked without fabricating a completion or an
aggregate grant. Pending metadata does not prove a successful external effect.

The following existing module explanations are retained outside the bounded
runtime carrier. No runtime code consumes these module docstrings; executable
AST, provisioned helper files, size limits and codecs stay unchanged.

`src/collegium_pipeline/investigation_mcp.py`

```text
Controller-owned, attempt-scoped read-only MCP evidence; never accepts caller snapshots.
```

`src/collegium_pipeline/ticket_cloud.py`

```text
Durable manual single-ticket intake/control; start drives the installed delivery loop.
```

`src/collegium_pipeline/base_refresh.py`

```text
Explicit, read-only Git proof for preserving a candidate after disjoint base movement.
```

`src/collegium_pipeline/candidate_transfer.py`

```text
Pinned producer checks and tool-artifact transfer; no model copying of file bodies.
```

`src/collegium_pipeline/claims_lifecycle.py`

```text
Yield only settled stopped epic compute; retain original ownership and admissions.
```

`src/collegium_pipeline/automatic_recovery.py`

```text
Authenticated current-native restore after an exited child or executor-lost retry.
```

`src/collegium_pipeline/aggregate_targets.py`

```text
Typed target requests reuse original signed witnesses without payload duplication.
```

`src/collegium_pipeline/template_decision.py`

```text
Verified decision admission into an exact installed current or retained template.
```

`src/collegium_pipeline/jira_export.py`

```text
Checkpointed, manual export of an approved paused graph. No blind write retries.
```

`src/collegium_pipeline/investigation_sources.py`

```text
Capture bounded regular-file excerpts from an independently pinned Git revision.
```

`src/collegium_pipeline/investigation_policy.py`

```text
Deterministic investigation routing and conservative, evidence-bound complexity.
```

`src/collegium_pipeline/control_plane.py`

```text
Independent timestamped status and durable cancel/drain mailbox for long starts.
```

`src/collegium_pipeline/bundle_main.py`

```text
Controller dispatch after authenticated runtime activation; hooks stay explicit.
```

`src/collegium_pipeline/working_service.py`

```text
Fixed v1 working-profile service authority; never a user-selected product task.
```

`src/collegium_pipeline/epic_drive.py`

```text
One native epic start: common DAG engine, bounded supervision and live control.
```

`src/collegium_pipeline/decision_handoff.py`

```text
Person-confirmed investigation decisions and sealed, paused delivery admission.
```

`src/collegium_pipeline/ci.py`

```text
Classify exact-head CI without turning pending/approval states into code fixes.
```

`src/collegium_pipeline/namespace_publication.py`

```text
Explicit child publication authority; immutable witnesses precede checkpoints.
```

`src/collegium_pipeline/external_review.py`

```text
Owner-selected external review findings enter the existing native repair loop.
```

`src/collegium_pipeline/epic_cloud.py`

```text
Manual cloud epic entry: same fence, journal and signed checkpoint as tickets.
```

`src/collegium_pipeline/candidate_artifacts.py`

```text
Bounded UTF-8 candidate transfer; file bytes never travel through model prose.
```

`src/collegium_pipeline/jira_projection.py`

```text
Read-only Jira workflow projection plans. A preview never authorizes a write.
```

`src/collegium_pipeline/quality.py`

```text
Strict acceptance of independently observed revision-bound quality evidence.
```

`src/collegium_pipeline/investigation_workers.py`

```text
Research packets over the existing authenticated, read-only worker contract.
```

`src/collegium_pipeline/credentials.py`

```text
Resolve the existing local credential only for the verified platform origin.
```


## Legacy queue-only receipts

When the helper returns only a queue item and execution stops before the SDK
records `broker_rpc_started`, recovery resolves that real item to its already
assigned native run. The same original operation/request/helper/code checks apply.
Both native item IDs must match the saved queue, and the original RPC intent must
precede it. No started or completion event is invented during observation.

The ordinary legacy reconciler may settle the original effect before a started
event is ever saved. Completed verification therefore retains the actual queue
lineage and checks the positive original native response; a queue alone never
proves success. An unavailable or ambiguous assignment remains held without a
replacement POST. A queue whose digest does not identify a committed legacy write
continues through the separately typed GET/cache verification path.

## Refusal recovery: retained internal explanations

### working_epic.module

Fixed isolated epic overlay of the installed DEV working profile.

### template_catalog.module

Installed-only template versions and read-only canonical profile selection.

### shutdown_service.module

Fixed DEV planning-only active shutdown fixture; no publication authority.

### shutdown.module

Durable manual admission stop and observation-only settlement.

### shutdown.interrupt_owned

Never force-close a turn record; only interrupt the confirmed current turn.

### session_effort.module

Opt-in ADR0077 continuation of an existing session; legacy workers stay fresh.

### session_effort.turn_evidence

Correlate this turn's immutable pin, echo and process; never whole-session tools.

### recovery_clients.module

Observation clients selected from each operation's trusted frozen settings.

### profile_bundle.module

Bounded lossless transport for repeated installed delivery profile settings.

### pilot_cloud.module

Exact-ticket manual pilot using the existing remote delivery engine.

### namespace_revisions.module

Keep a child's accepted model revision distinct from its live graph target.

### manual_delivery.module

Bounded delivery inside one person-started installed automation run.

### epics.module

Immutable epic DAGs over the existing ticket engine; no merge authority.

### effort.module

Observe the real harness process through a pinned first tool call.

This proves client launch configuration, not a provider's internal computation.
The worker's final message is never accepted as configuration evidence.

### effort.commands_equal

Permit Python formatting only when the quoted shell frame is unchanged.

### effort.runtime_evidence

Consume authenticated platform observations, never a worker's result JSON.

### continuation_recovery.module

Import uncertain continuation phases without replaying session mutations.

### automatic_service.module

Pinned DEV-only three-cut recovery fixture; never a product fault switch.

### artifacts.module

Content-addressed immutable JSON artifacts for the serial coordinator.

### aggregate_recovery_legacy.module

Original legacy native receipts in a mixed DEV journal; no aggregate grant.

### aggregate_recovery_legacy.receipt

Verify one original mutation without trusting the local completion cache.

### aggregate_migration.module

DEV migration refusals proven before any writable checkpoint boundary.

### aggregate_migration.migrate_cloud

Native-person metadata cutover; ordinary delivery fencing remains held.

### aggregate_migration.rejection

Use native output from the exact approved metadata executor, never failed alone.

### candidate_recovery.module

Owner-supplied untrusted patch recovery, gated by remote precommit evidence.

### candidate_recovery.failed_frame

Select the failed launch, even when its sandbox later exported files.

### candidate_recovery.recover_checked

Owner imports checked bytes without accepting a rejected producer verdict.

### candidate_transfer.describe

Describe the pinned producer contract without model copying of file bodies.

### candidate_transfer.bootstrap

Recover exact input from the harness-owned original user message.

### candidate_transfer.replay

Keep the persisted artifact-worker input across bundle updates.

### epic_drive.observation_seconds

A template observation allowance does not renew Git authority lifetimes.

### epic_drive.flush_resource_step

Progress one root, after mailbox processing; the cursor is only fairness.
