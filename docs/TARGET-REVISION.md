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
