# Shipyard-to-Collegium completion plan

Status: active implementation plan, 2026-12-01. The owner requested autonomous
continuation to full implementation, with involvement when a real decision or
capability is needed. This is not permission to change PROD, enable schedules,
merge product PRs or touch pdffiller-ai-assistant PR895. Existing proposed SPEC
requirements remain open until evidenced; service acceptance does not erase them.

## Current delivery boundary

Observed locally after PR38: main33dc1d0, controller/investigatev39/controlv14
byte-match committed main; both DEV installations synced; all44paused. Source and
main CI512tests/Ruff green. Known private worker model/effort pins unchanged.
PR34/35 automatic PR context and native one-start→green PR verified. PR36/37
explicit Jira preview/apply and observation-only repeat verified on service254,
without touching preview-only253. PR38 compacted transport to canonicalBase85:
controller244623bytes saves9074, identical compressed archive/modules/checkpoints,
legacy and QA supported; native preflight succeeded,0agents. No generic product
epic profile is implemented yet; .planning/DEV-PRODUCT-EPIC-PLAN.md is next.
Latest proof: reports/dev-runtime-base85-verification.json.

## Delivery queue

1. **Installed PR context + useful long-start observation — completed PR34/35.** Complete the original
   single manual start at .local/pr-context-live/start.json. Verify untouched auto
   PR body against the installed renderer, current-head CI and authenticated artifact
   bytes. The same task implements advisory progress in the remote-only operator.
   Do not submit a replacement start, repair its candidate or edit its PR description.
2. **Jira workflow projection — explicit manual adapter completed PR36/37; product policy still explicit.** Add a configured, project-scoped snapshot/preview
   contract and explicit run-state-to-transition policy. Discover permitted transitions
   before a write; preview missing mappings instead of guessing status names. Bind
   immutable issue ID, current update/status and policy revision. Then connect a
   separately authorized write adapter with durable identity/readback, so a failed
   projection never reruns implementation. A service issue/policy is required for
   live transition proof. No automatic Done merely because a PR is green.
3. **Reusable product epic configuration — NEXT.** Separate fixed service fixtures from
   normal bounded repository graph/integration configuration, explicit child/final
   targets and review policy. Preserve path capacity, dependency evidence and
   serialized merge reconciliation. Product merge authority remains explicit; do
   not grant arbitrary-repository or default-branch merge authority as a shortcut.
4. **Durable external events/reconciliation.** Implement provider event identity,
   durable receipt/processing/replay and authoritative refetch, retaining polling
   for missed/self-generated events and bounded transient retry/backoff. A webhook
   must never be treated as current quality evidence or direct write authority.
5. **Operations and budget policy.** Add coherent run/epic readiness, blocked reasons,
   required human action, evidence links and bounded retention/metrics; aggregate
   emergency admission/write controls must preserve reconciliation of in-flight
   effects. Unknown gateway billed USD remains unknown; do not claim a hard billed
   ceiling from token estimates or bypass required validation/review to save budget.
6. **Coordination deployment decision and remaining acceptance.** Resolve the SPEC's
   proposed database/artifact ownership before claiming multi-writer production
   semantics. The current serialized native SQLite/checkpoint model is deliberate
   DEV architecture, not proof of PostgreSQL. Build against a reviewed choice and
   available DEV capability, then verify the basic combined flows, not a gratuitous
   fault/effort campaign. Update A01-A20 with actual evidence and explicit limits.

Each increment: proportionate recon/plan, scoped implementation, relevant tests,
review, exact-head source CI and reviewed DEV installation. Keep source publication
maps and old receipts immutable; never sweep the dirty host checkout into a commit.
The owner's active autonomous completion goal covers normal checked own-source
merges and DEV updates needed for this port; product merges remain separate. Any required credential, Jira policy or deployment approval is requested
only after the concrete plan/change is prepared and other useful work is complete.

## Completion definition

Full completion requires the accepted original requirements to have corresponding
implementation, usable DEV configuration and evidence. Unavailable billing or
unmade deployment decisions remain explicit gaps; neither relabel the old baseline
nor silently lower the SPEC. The goal stays active while required work remains.
