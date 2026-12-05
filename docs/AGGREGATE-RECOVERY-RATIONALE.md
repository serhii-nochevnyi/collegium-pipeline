# Aggregate source rationale

Explanatory comments moved out of the pinned runtime source to preserve its existing expansion bound. Runtime statements, guards and limits are unchanged by this move; the before/after ASTs were compared.

## scripts/aggregate/bindings.py

### durable_tick
Every caller waits for the existing native write-ahead checkpoint before
proceeding. This is not a new independent persistence or execution loop.

### _store_profile_matches
The native pin includes limits; the legacy RPC pin has its own projection.
Both must describe these exact live files/scope, not arbitrary alternatives.

### capture_upgrade
Keep the existing compiled strict TLS/archive custody path. Do not execute
an arbitrary callback returning alleged native state bytes.
Every byte, including terminal/spent rows and still-retained old receipts,
remains bound. Counts describe the obligations; none are filtered away.

## scripts/aggregate/native_reply.py

### _upgrade_plan
The approved entry verifies the captured archive and this map on the
first transition, then all later writes retain validated native custody.
Its loaded-base guard also forbids bootstrapping over missing history.
Do not depend on the old archive still being retained after many commands.

### read
Construct our compiled strict transport; an existing controller HTTP
instance may predate curl hardening. Copy only its same-server access.

### _read
Approved authority code validates signatures/credit on every commit. Here
additionally fence exact identity in the bytes retrieved via native TLS.

## scripts/aggregate/client_rpc.py

### _before_post_refused
Persist known non-submission when possible; a failed tick still cannot
make a POST happen. Cold restored state1 stays observation-only.

### submit
This compiled strict transport never reuses a caller's old request method.
The native manual API has no atomic code precondition. Operationally the
approved target must stay fixed through this last HTTP gap; consumers
still verify its exact committed producer before any external permission.
Native manual API has no caller idempotency key. A failed POST may
have enqueued/started a run, so do not roll back or prepare again.

## scripts/aggregate/consumption.py

### _unstarted
Only the typed immutable-byte cache has idempotent multi-attempt ACKs.
It cannot carry repository/paid effects and never refunds a write grant.
A semantic done marker does not identify which of several outstanding
network attempts it observed. Keep that ambiguous history held.

### _consume
Fence stop/settlement/registry changes during the source checkpoint. A
failed final fence cannot restore the first-use flag; reconcile instead.

## scripts/aggregate/job_settlement.py

### settle_job
Reuse the authority's strict actual-turn verifier. The actor will
independently verify these facts again before committing usage.

### settle_ready
Missing native terminal facts cannot free this job's capacity.

### finish_root
A prior close request owns the root until its exact result is ACKed.
A staged usage/absence RPC with positive no-POST state can use
its original phase (or guarded owner-change retirement). This
never authorizes fresh reserve/prepare/submit or a staged close.
Observe/ACK the exact already-submitted phase, including admission
phases caught by shutdown. Never create a new prepare/submit here.
Authority close independently rejects unresolved paid jobs and writes.

## Manual shutdown and permanent absence

Automatic job abandonment still requires the root's explicit opt-in. An authenticated
manual cancel/drain separately authorizes retirement under the reviewed source guard;
it does not authorize fresh worker admission. A session with no prompt-attempt or
first-prompt claim needs a durable, immutable absence barrier. Authority verifies
that source proof again before preparing the original `absent_job` command. The
controller clears the pending local job only after the actual native absence ACK,
and reports a closed shared root only after its original close command is ACKed.
Unknown prompt effects retain their claim. No synthetic attempt/no-call pair is
written to qualify a job for retirement. Ordinary green-PR accounting keeps its
reservation for authorized follow-up work.

## Prepared retirement support — additional explanatory comments

These comments were moved without changing the executable AST; every guard and module remains in the pinned archive.

### scripts/aggregate/actor.py

Persist an unchanged ledger under this successful writer. A denied
native run must not poison future base verification or reset state.
No local state change until actual executor and current committed base
are re-observed. Source authorization never grants an external operation.

### scripts/aggregate/admission.py

A failed first checkpoint cannot discard this stable UUID.
Only the authenticated original receipt is a semantic phase result.

### scripts/aggregate/broker_http.py

A new owner cannot reuse an old attempt's authority. Renew only with
positive pre-submission proof; any consumed/uncertain effect keeps its wire.
Read authority remains valid after its original owner has stopped.
This validates the complete frozen typed payload and, for namespace
profiles, the existing immutable context reference without preparing it.
The helper and grant both remain pinned after the source checkpoint.

### scripts/aggregate/client_ack.py

This invocation has not returned a payload, so no ACK POST can have
been authorized by it. Preserve this local positive before-return
fact. A cold restored state1 remains observation-only; never infer
non-submission merely from a failed checkpoint/unknown remote state.

### scripts/aggregate/client_hold.py

Pin the complete external trust anchor using the same real write-ahead path.
This preparation never returned permission/payload to its caller.
A local retry can persist the positive before-return fact; a cold
restored state1 still cannot assume that a POST was not sent.

### scripts/aggregate/continuation_receipts.py

The protocol turn GET is scoped to this session and omits agent_id.
Its agent/project/runtime identity comes from the exact session above.

### scripts/aggregate/continuations.py

This is the first dispatch of a distinct, already budgeted new job. It is
not a replacement for any old uncertain prompt or a release of its charge.

### scripts/aggregate/custody.py

Job identity/stage/maximum never change; actual usage may be
supplied exactly once, in submitted -> settled, even if overage.

### scripts/aggregate/entry.py

This plan is a file in reviewed native code, never event/task data.

### scripts/aggregate/jira_export.py

Settle an original positive refusal before traversing earlier successful
issues/links, whose present readback is irrelevant to that no-write proof.
Check receipt before opening MCP; a visible marker cannot replace causality.

### scripts/aggregate/job_abandonment.py

Later attempts rejected by the permanent guard may add more paired
no-effect markers. They cannot change this original immutable barrier.

### scripts/aggregate/ledger.py

Reserve identity AND terminal-result storage before any paid job.

### scripts/aggregate/native_execution.py

A committed current-code producer is authenticated normally. Repeats
still write a contextual heartbeat, never copy an old state over it.

### scripts/aggregate/native_state.py

Native sortable_id("itm"): now_ms minimum width13 + sequence width6,
then underscore +12 random hex digits. It is not a UUID-style identifier.

### scripts/aggregate/pool_route.py

A green PR, block or failure can still be resumed for authorized
repair. Flush usage, retaining the root reservation for that owner.
NativeJobs.execute_packet ignores dispatch's result and polls;
no dispatch intent or paid session exists while admission is held.

### scripts/aggregate/settlements.py

A refused retry does not disprove an earlier ambiguous semantic write.

### scripts/aggregate/state_file.py

Even a denied first reservation must have response credit BEFORE evaluation.

### scripts/aggregate/worker_http.py

Atomic absence check + marker: another invocation cannot claim
and submit this same selected attempt after this refusal.
Freeze caller-owned objects before validation and network submission.
Preserve the coordinator's existing unknown-launch recovery path;
never include raw response bodies or credentials in its journal.

### scripts/aggregate/writes.py

Verify the same positive source facts the authority independently reads.
Repeat this checkpoint after an interruption; never submit absence before it.

## Prepared-only retirement

The new typed absence variant names the root and job and requires `prepared_only: true`.
The authoritative ledger atomically checks both the job's immutable root and status 1
(no submission permission was issued). Status 2 is refused even when the source has
no session. Status 4 permits an idempotent repeat; old absence commands retain their
original semantics. This neither calls the global stop nor creates a dispatch intent,
NoCall marker, session, usage claim or synthetic native grant.

The source requires its original acknowledged prepare request and a manual shutdown
fence, with no submission phase or dispatch history. The normal worker path
may already contain `job_started` metadata; that is not a paid submission.
The retirement test traverses `NativeJobs.execute_packet` and interrupts before
the submit phase, rather than fabricating an admitted-only worker history. Readonly authority verification
reuses the observation checks with history obtained from native client-history
verification; ordinary permit consumption continues to resolve its own binding.
Capacity is released only through the original retirement ACK and root-close ACK.


## Investigation worker admission and terminal accounting

The read-only investigation cloud entry validates aggregate settings before recovery,
configures the same native controller, and attaches the exact `InvestigationJobs`
type to the shared worker route. Arbitrary subclasses remain refused. Preparing
captured Git/MCP evidence does not reserve a root or launch a paid worker. Root
reservation is lazy, before the first actual paid dispatch, with the investigation
budget and the existing per-stage classification. Direct engine execution still
requires the authenticated route; adding a configuration flag cannot bypass it.

Each paid investigation worker uses the existing prepare/submit/receipt/ACK
protocol. Investigation ticks flush original worker accounting even after the
logical state reaches its terminal decision stage. `ready_for_decision`,
`needs_input`, and `decision_approved` close their root only after actual worker
settlement. Blocked runs retain their reservation for explicit bounded repair.
The resource projection is checkpointed and returned by status. Human decision
preview/approval requires ready accounting with the original close ACK; the
existing native person-decision checks and DEV/PROD evidence checks remain.

Local validation covers exact pool wiring, refusal of unrouted/subclass pools,
terminal running-worker retention, original usage and close ACKs, repeated
finalization without duplicate commands, and the complete sourced investigation
flow. These are fixture-backed source checks, not installed DEV acceptance.
The shared fixture now follows event types and tool IDs rather than obsolete
positional offsets, and preserves session-create metadata for recovery reads.
No runtime proof policy, effort policy, token ceiling, codec, or MCP authorization
was weakened. The full investigation worker suite passes; an unrelated cloud
fixture still attempts a PROD runtime-carrier cutover that the existing DEV-only
guard correctly refuses. That cloud fixture is not claimed green.


## Review17 basic-path repairs

Investigation terminal accounting passes its close authorization into the shared
route before reconciling an existing close phase. A cut after creating that phase
but before posting now resumes its original request and ACK; it does not first
enter a permanently held close=False route. The route retains its original HTTP
identity checks. The injected lost-reply wrapper also preserves origin/header
metadata required for controller setup. Aggregate mode explicitly refuses the
legacy reply-cut diagnostic before native calls: its wrapper is not the shared
admission HTTP route. Normal tick/recovery stays supported; no artificial lost
reply or successful aggregate fault-injection service is claimed.

Migrated recovery recognizes the supported investigate events while retaining
native source pins and actual person/attempt checks. Live operations still require
live=True; unknown operations and agent-origin events remain refused. The
independent cancel selector preserves every earlier cancel request before the
first fence, and shutdown replay chooses the same retained cancel. Signed
multi-request crash permutations are not claimed covered by the basic selector
test. The unrelated cloud-fence fixture now tests that fence directly without
building a PROD bundle. All eight cloud tests pass.

Target-refresh stop replay now calls the same persisted-preview authorization
as the live registry. It compares the exact held graph/source/target preview or
checks the original sealed prepared witness. It retains native person/event
verification before replaying a stop. A stale but native person command cannot
qualify merely by presenting correctly shaped digest strings.

Mailbox publications retain their actual native publisher identity; a manual
request freezes that original identity separately from later publishers. Channel
consumption obtains the historical publisher/control code versions, resolves the
single matching original control binding, and authenticates it before recording
or applying the stop. Rollout cannot bind an old request to new control bytes.
Repeated identical native commands remain idempotent; an explicit new same-mode
manual command can renew legacy evidence. A mode lacking its native request
identity is refused with a reissue instruction.

Nonterminal resource-projection replay now recognizes only a derived status row
with the native accounting frontier and exact surrounding custody. Held/denied
is conservative display data: it cannot release capacity or authorize completion.
Ready with a retained reservation is recomputed using the existing authenticated
ACK reader, which deliberately has no submit/ACK mutation methods. Root closure
still requires its actual original close ACK. The full database witness must
match after reproducing that one display row on a disposable comparison copy;
no authoritative admission, usage, write, receipt, policy, or capacity changes
are copied from a self-declared resource status.

SDK-backed cuts cover held and ready-with-reservation states, repeated matching
with no extra commands/Git mutation, and refusal to upgrade a pending hold to
ready. The current cohort still needs independent follow-up and installed DEV
acceptance; it is not an approval or a claim that every combined investigation
crash permutation was exercised.


## Finalization contract (moved from SDK docstring)

One bounded finalization tick; close only after every admitted job settles.

Closing is a native RPC and needs its own original receipt and ACK. No job,
worker or write is launched here. Unknown outcomes keep the original hold.


Settlement ticks progress one available settlement while keeping independent running jobs viable.

## Review18 recovery repairs

Mailbox requests retain two independent witnesses: the original request's
historical publisher/control code, and the current refresh attempt's historical
control binding and exact native person event. A refresh does not relabel an old
request with its own attempt or assume both code versions are identical. Legacy
requests without a publisher are refused and can be reissued explicitly even
after a terminal resource-ready snapshot.

The sole unsubmitted close-phase projection copies metadata onto a disposable
native comparison journal. It requires the checkpoint's original actor, exact
request UUID/digest, an already terminal investigation or authenticated shutdown
fence, no pending command, and acknowledged retained reservation/settlements.
The complete surrounding journal witness must match. It creates no RPC, grant,
worker, session or receipt. An SDK-backed migrated-successor test exercises a
process loss before durable_tick and completes the same close intent afterward.
Its HTTP/native execution metadata are fixtures, not installed DEV acceptance.

Non-closing finalization also requires the original reserve ACK, including the
cut before a request row exists. Investigation status/evidence/decision-preview
checkpoint origins use the same allowlist as the recovery writer. Comparison
resource projections never emit ordinary delivery-progress output.

## Controller explanations moved for the unchanged script budget

Pinned target helper sources remain byte-identical. Only controller comments moved; full executable ASTs are unchanged.

### recovery.py

Main DEV only: unchanged full target/owner/grants/files except the exact
reviewed origin-capable codec. Legacy stores retain their frozen codec.
Main DEV's legacy zlib store -> the existing XZ codec. Every other byte
of the store's owner, target, grants and trigger remains pinned.
Never normalize an origin-capable codec into another legacy grant.
Both versions are exact installed authority, not a journal-supplied
settings blob. Resolve the anchor too before permitting a shared
final branch across independently pinned template broker versions.
Only exact installed profiles in the trusted registry may differ in path/broker
authority. Recovery uses the originating profile and remains observation-only.
An unknown submission is looked up, never blindly resubmitted.
The signed store refused without adopting a new head. A full
upload needs head + incoming, rather than head + delta + rebuilt.
Its normal CAS and budget checks remain authoritative.
An upgraded store may index a head written by the legacy zlib
client. Preserve its original ID rather than re-identifying it.
Ephemeral proof for adapters that require a fresh completed write-ahead
boundary. It is not restored or inferred from an earlier checkpoint.
Initial tick failure happens before the state machine. Require the captured
run rows/events and delivery documents to remain exactly unchanged.
Store the ACK before publishing local adoption and removing its retry handle.
Only a checkpointed direct response is an original receipt. No POST,
grant consumption or matching-text/session-name discovery here.
The user.message is the server's stored exact request and trace joins it to its turn.
A valid adopted checkpoint after this lost run must never be rolled back.
Only authenticated controller snapshots may be opened as SQLite.
Native custody binds metadata; Registry still verifies graph/profile seals.
Restart order: immutable artifacts, atomic database replacement, receipt.
Keep a consistent prior database for an operator, never copy a live WAL file.

### delivery_workers.py

The original QA bootstrap selected npmjs for public names even though its
lockfile resolves every scope through authenticated Artifactory. Correct
setup only; the mandatory test commands and acceptance scope do not change.
Inputs are JSON data, never interpolated as shell syntax. Runs only remotely.
Keep the signed receipt visible in the tool result. Claude persists large
stdout as a file and exposes only a preview; that is not acceptance evidence.
This protocol is opt-in in the frozen execution policy. Old literal
and retained profiles must reproduce their admitted packet bytes.
Review reads the published, pinned diff; repeated source text grows
both the prompt and the independent recovery snapshot needlessly.
Recovery may have identified the existing named session before its
prompt response was observable. Continue only its original idempotency key.
Admission may precede a checkpoint outage by hours. A stage execution
budget starts at its actual turn, never at an unstarted admission.

## Reserve retry and successor preparation

job_settlement.py: Bounded settlement RPCs from verified terminal facts, never inferred absence.

admission.py: Bounded source admission ticks: reserve -> prepare job -> submit -> ACK.

These two module explanations moved here to retain the512000byte SDK expansion ceiling while adding the original reserve-request retry. No guard, module, receipt or codec was removed. Pure preparation comparison recognizes only exact native-plan reserve/close metadata and positively retired reserve/close generations or generations justified by their original acknowledged denial; it issues no request or ACK.

Review19 follow-up also selects the actual staged child root when the prior
shutdown checkpoint is epic-scoped. Reserve/close-generation comparison requires either the old request's permanent
no-post retirement or its qualifying authenticated denial and confirmed ACK
already present in native custody, the exact historical binding, a distinct
request UUID, and the next bounded generation. Close still requires its
acknowledged prerequisites. A reserve phase is compared only with its original native-plan
reservation and checkpoint actor. Tests cover the child cut, a second executor
loss, and the reserve cut without submitting a request from comparison.

Terminal legacy reissue is restricted to the same mode with missing evidence.
The original historical publisher/control binding must be resolvable before
acceptance; after rollout a stale snapshot is refused with an instruction to
publish the current controller snapshot first. The ordinary controller exchange
already publishes before refusing legacy evidence. A settled drain cannot be
replaced by cancel. No legacy request is relabelled with a successor publisher.

## Reserve retry implementation notes

unsubmitted.py: Permanent source retirement of positively unsubmitted RPC requests only.

client_rpc.py: One fixed native POST after signed source preparation; never automatic replay.

The reserve retry rebuilds the command with the actual current writer and retains unavailable preflight as a held result. Comparison preserves original SQLite rowids when replaying a generation, and retains the actual earlier retirement actor instead of relabelling it. The module explanations above moved here to keep the unchanged SDK byte ceiling.

Review20 follow-up replays permanent retirement through the existing positive
no-post source method on a disposable journal. The observer has no write-ahead
callback: the expected missing-write-ahead refusal occurs after that method
commits its local barrier, and the complete journal must match. No checkpoint,
receipt, NoCall response or native grant is fabricated. A first reserve also
requires an unfenced native worker awaiting dispatch, an unresolved write intent,
or the original custodied epic integration preparation and authority. Every new
mailbox request validates its original publisher/control binding before replacing
evidence; the deployed entry emits a fixed recovery action for stale snapshots.

The RPC pre-POST rollback applies only to the invocation that owns the returned preparation and has not POSTed it (`client_rpc._before_post_refused`). This comment is kept here to preserve the unchanged 512000-byte SDK archive bound.


Known follow-up: loss after an ACK transaction commits but before its checkpoint
can leave the confirmed-ACK local tail ahead of native custody. The staged-phase
comparison intentionally does not invent the missing acknowledgment from local
state. A dedicated authenticated read-only ACK projection remains to be added;
this rare cut currently fails closed and is not included in native acceptance.

Pending job settlement is resumed through `settle_job` for both prepared and
submitted requests. That path rebuilds the command with the current writer,
including after an original stale-attempt denial, instead of spending a new
bounded generation on the historical writer.
