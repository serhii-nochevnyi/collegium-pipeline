# Jira workflow projection apply and reconciliation

Status: next implementation slice, after merged/installed PR36 and native preview.
Current maina865366, native controller/investigatev37/controlv12. Preview source and
main CI496 green; source/grants/config are unchanged outside reviewed preview.
The full-port goal stays active, DEV schedules paused, no product merges or PR895.

## Existing evidence and non-goals

SNTEST1-253/id798312 is a PREVIEW-ONLY fixture. Its original Task requires no
transition; the user-facing scope promised unchanged status. Native admission and
preview succeeded with zero agents/tokens and real Jira status/update metadata.
Its pipeline rootbabe54d1-d0e9-4486-b589-a21d4000e9a5 was cancelled afterward;
Jira status10500 and update2026-12-01T19:54:36.559+0000 remain unchanged.
Do not transition/recreate/re-admit that fixture silently. Any live apply proof
needs a distinct deliberately scoped service fixture and its durable create intent.
Do not choose another product pilot or use PR895 for tests.

## Recon and important boundaries

- Upstream primary tool `transitionJiraIssue` is already available in host tools;
  its input schema was read through ALL_TOOLS. It accepts cloudId, issueIdOrKey,
  transitionId and optional historyMetadata, fields/update/sprint/backlog. This
  slice uses ONLY immutable issue/transition IDs and an action history marker;
  do not send comments, sprints, user edits or dynamic arbitrary fields.
- The existing native writer pattern is
  `connection.call('executeWrite', cloudId=..., name='...', inputs=...)` as in
  jira_export.create. Verify this operation's real DEV grant/schema before use.
  A scope/filter/OAuth refusal requires a concrete owner-console request; do not
  prove native writes by calling the host primary tool instead or bypass a filter.
- Current signed recovery accepts only broker/session_create/prompt/tick effect
  kinds (recovery.py around1041). Add typed Jira-write recovery deliberately.
  Do NOT hide a Jira write in an untyped tick or weaken the GitHub broker's scope.
- Existing approved delivery profile bytes/digests and frozen jobs must survive.
  Separate versioned projection/write policy from them; default remains disabled.
  Keep cloud/repository bound to the existing intake mapping, immutable project
  and issue-ID allowlists and current run/acceptance/revision evidence.

## Implementation sequence

1. Define a scoped service write policy with writes disabled by default, no
   product mappings, explicit issue/project IDs and no implicit Done mapping.
   Preview captures exact policy, run/revision, status/update and permitted move.
   Native apply accepts only an existing root and exact approved plan digest;
   person-authenticated manual action and paused DEV remain mandatory.
2. Re-read Jira acceptance and status before a write; preserve lossless Task
   normalization used by intake. Changed requirements/identity/project, human
   completion, changed plan/update, missing transition or screen fields must hold.
   Read-then-write is not an atomic Jira compare-and-set claim.
3. Persist a transactional outbox/intention with stable action ID before transport;
   include a historyMetadata marker where supported. Add the typed signed
   checkpoint descriptor, restore validation and observation-only reconciliation.
   Pending unknown actions block replacement writes for the same issue. No blind
   retry after timeout/lost response; a known at-target state may settle the desired
   outcome without claiming who caused it. Unknown/non-matching observations stay
   visible and cannot start replacement workers or rewrite the task.
4. Checkpoint/read back completion, repeat the same action without another post,
   retain original failure/provenance, and keep projection independent of delivery:
   retrying projection never reruns planning, implementation, review or CI.
   Do not grant the reconciler a write-capable path.
5. Cover the basic success+repeat, lost-response reconciliation, changed acceptance
   hold and zero-worker native handler behavior with focused tests. Rebuild only
   intended DEV runtime/modules while preserving historical broker/store code.
   Check the256000byte code.files limit (current249439); never drop gates/modules
   ad hoc to fit. If necessary use a separately explicit, verified build encoding
   change rather than expanding model/secret/network authority.
6. Scoped review, source CI, normal own-source merge and reviewed DEV installation.
   Then one fresh tagged SNTEST1 service record with an observed permitted target,
   native apply+readback+repeat, no implementation worker, no product writes.
   Report exact create/transition counts separately. Keep all44automations paused.

## Completion evidence

A real DEV native transition and same-action repeat, unchanged canonical delivery
identity and no paid rerun; an unknown outcome is reconciled without duplicate post.
This closes the implementation path, not unconfigured product workflow policy.
Remaining full-port work follows PORT-COMPLETION-PLAN.md; do not declare the goal
complete because preview or a single service transition passed.
