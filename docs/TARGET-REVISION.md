# Target revision foundation

Status: source-only. There is no installed helper, manual command, controller
route or additional write permission for this capability yet.

`target_revision.py` defines a separate, one-root DEV policy and signed request.
It binds the original template/config/graph/bootstrap and child identities,
admission target, exact integration and proposed target commits, hold and child
receipt digests. The stable action identity excludes the observation envelope;
its intent timestamp is part of the signed core and fixes the canonical Git
commit identity across renewed authority envelopes. The future durable adapter
must retain that core.
Only the first target revision is supported. Existing namespace policies and
their frozen helper pins are unchanged.

`epic_target_broker.py` is an injectable Git backend. Its caller must authenticate
the native person operation and exact hold, prove the prior writer is settled,
and preserve the original intent before calling it. An HMAC alone does not grant
that authority. There is deliberately no executable entry point or fallback
owner verifier.

The backend verifies complete original signed child merges against actual Git,
repository identity and aligned provider/Git refs. It merges the exact current
target into the exact integration head with ordered parents. The raw tree delta
against the new target must equal the original accepted delta, including paths,
blob IDs and modes. Thus target changes to modeled content conservatively hold
instead of changing an accepted implementation. A conflict changes no ref.

One compare-and-swap push can append only the proven descendant to the root's
integration ref. No default or child ref is written. Signed readback binds the
action, policy, root, graph/config, parents and tree. Repeated observation returns
the same commit and receipt without writing. If the target advances after the
effect, that receipt remains valid historical evidence while `target_current`
is false. Missing or split readback remains unresolved; it never grants a retry.

Before DEV activation, implement the separately pinned owner verifier and helper,
durable intent/recovery and immutable revision record, effective-base recognition
after old-action synchronization, current-target probe identity/closure, and
fresh independent combined validation/review and CI. The original children,
admission and historical quality stay intact. Retained roots without this new
authority continue at `waiting_final_target_refresh`. Final PR merges remain
manual and schedules remain paused.

The actual-Git tests cover accepted three-child history, exact target merge and
readback, later target advance, conflict refusal, unsettled writer refusal,
invalid child evidence and split provider views. They do not prove installed
authority, cold restoration or native end-to-end target refresh.

## Owner, settlement and durable adapter

The source now includes a separately packaged typed helper entry and controller
adapter. These remain uninstalled: no controller command or new write grant is
active yet. The supplemental literal-root policy also pins the three original
helper IDs; requests bind a canonical settlement digest. There are no deployed
consumers of the earlier source-only schema to migrate.

`target_prepare` validates the derived template's full canonical membership,
root and child acceptance, every combined/child worker and all original broker
intents. It derives complete session/turn/agent evidence and known mutating RPC
handles from that adopted journal. Unknown submission, active dispatch, pending
original effect or any prior final-publication intent holds. Known prior helper
runs must be terminal through the original scoped provider handles.

`target_authority` authenticates the exact stored person-started
`refresh-final-target` event, current paused DEV controller and latest attempt.
The event binds the root, original hold, integration head and proposed target.
It checks original worker turns and current session status, and verifies all
known previous mutating helpers have ended. The helper rechecks owner eligibility
after the last potentially slow ref reads, then the backend fences expiry
immediately before Git CAS. Old namespace helpers reject this new operation;
their code, ownership leases and frozen pins are preserved.

The helper has a single original core reservation and exposes only signed target
revision and original readback. It has no ordinary GitHub write route. Observation
uses its original authenticated owner even after that attempt ends, does not
reserve another intent, and does not require historical workers to remain idle.
Its complete file closure can be materialized and imported independently.

`target_client` binds the helper identity/code pin and complete prepared payload
into an additional signed journal witness. Normal brokerage checkpoints that
witness and the original intent before the effect. Repeating preparation keeps that same core, helper and canonical commit.
Unknown or accepted outcomes are observation-only. Positive no-effect evidence
from a failed pre-RPC checkpoint can authorize a fresh current-owner envelope
for the same core; that retry authority is separately signed and persisted.
Expiry alone never permits a retry or a replacement. Typed checkpoint recovery verifies the original native event and
uses only the frozen observation witness. The signed cold-restore test loses a
simulated accepted publication response, imports through the actual checkpoint
handler and recovers with one original mutation and zero recovery mutations.
Git publication itself is independently exercised by the actual bare-Git helper
tests; the cold-restore transport is a controlled provider fixture.

Still required before live use: install the separately reviewed helper and
supplemental controller policy, expose the manual preview/refresh route, adopt the
receipt as a verified effective revision alongside admission, handle current-target
probe ownership/closure, and require fresh combined validation/review and CI before
publishing the final PR. This adapter does not clear quality or rewrite target
bindings by itself. Schedules remain paused and final merges remain manual.

The controller adapter requires a fresh completed `WriteAhead` receipt for the
exact descriptor, owner generation and latest intent/effect-attempt sequence.
That per-call permit is consumed before one RPC; direct mutation, missing hooks
and hooks that did not durably save the checkpoint cannot dispatch.

A cold checkpoint may precede the local RPC handle record. Absence of that handle
is not proof the old helper ended: all original effects must be reconciled or
positively unstarted, all three original helpers must be explicitly idle under
their frozen code/ownership pins, and the current parent must be the new refresh
operation that the old namespace owner gate rejects. Known mutating run IDs still
need terminal provider evidence. The absence of any root final-publication intent
also excludes an old queued final-only action; that broker cannot write the root
integration ref. The independently checked helper boundary covers this case
without guessing a missing provider association.

## Receipt adoption and publication consumers

`target_state` verifies the original prepared witness, broker intent/attempt/done
ordering, signed readback and independently computed canonical Git commit ID
before adopting a revision. The admission publication record and child identities
remain immutable. A separate signed adoption record preserves prior quality,
state and budgets; only current combined quality is cleared. Old action replay
cannot overwrite the authenticated effective head/base. A cancelled root stays
cancelled; another default-target advance holds for a new policy decision.

The adopted execution lane skips the old cache/bootstrap and child dispatch. It
checks the original children, current integration and target refs, and the same
owned probe before requesting new independent combined validation and review.
Probe metadata lag can wait only while actual refs match and the metadata base
is either the original admission or the adopted target. Native integration CI
must come from that probe's PR workflow and pinned provider before publication.
Final readiness is withheld until the owned probe closes after final-PR CI.

Repeating a closed-probe final publication is observation-only. Its recorded
head/policy must match, the actual original probe must still be closed and owned,
and the current final PR's identity, refs, mergeability and PR-specific CI are
read again. A temporary missing final workflow can recover on the next repeat
without requiring an open probe or creating another branch/PR. Public status
summaries expose only five revision identifiers; full signed history remains in
the checkpoint. Signed checkpoint import and subsequent ticks accept this exact
original refresh lineage without borrowing another owner's authority.

The raw entry delegates existing hooks to the verified compressed runtime to
keep the installed code.files within its platform budget. This extraction
preserves function signatures and implementation ASTs; it adds no command.
These consumers are still not native end-to-end acceptance. The manual route,
literal supplemental policy/helper installation, separately scoped adopted-probe
closure and first live fresh-quality/final-PR verification remain required.
