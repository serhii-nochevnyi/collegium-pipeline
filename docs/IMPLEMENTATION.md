# Implementation plan and current DEV baseline

Updated 2026-11-30. The installed DEV conveyor has verified normal service flows
for a single working task, dependent epic A/B→C, sourced investigation, operator-confirmed graph handoff and manual
intake/control. Development uses the owner's private Claude connection. Effort is
accepted, all schedules remain paused, and a product Jira pilot is not selected.

This replaces the early39-test prototype status. The initial SPEC.md remains the
full design proposal. It does not override later owner decisions or prove that
all A01–A20 requirements are implemented. See the [full evidence and gap matrix](DEV-PLAN-ACCEPTANCE.md)
and [current readiness](DEV-READINESS.md) before planning the next slice.

| Slice | Implemented and verified baseline | Still outside accepted product scope |
|---|---|---|
| 0: readiness | DEV API/CLI, project Vault control binding,18 private workers, scoped App broker, packaged bundle and native read-only preflights. | Production database hosting/credentials, billed-cost authority and optional DEV observability MCP prerequisites. |
| 1: task→PR | Fixed working text task, independent plan/code review, meaningful validation, actual red CI, bounded correction and green PR14. Jira read/normalization is verified separately. | Chosen real Jira ticket→PR, Jira workflow projection and product execution activation. |
| 2: durability | Serialized controller, signed checkpoint/outbox recovery, uncertain-effect reconciliation and canonical action identities; native historical recovery evidence is retained. | PostgreSQL multi-writer coordination and distributed interruption/race campaigns. Basic public ticket/epic cancel/drain and active-turn contract settlement are implemented. |
| 3: epic | Native A/B parallel work, C after actual accepted dependency merges, exact fixture tree, independent combined review and green integration CI. Resource/canonical-identity contracts have focused tests. | Product integration/final-PR policy and multi-writer stress acceptance. The isolated service final PR19 has its own green CI. Working service merges use a separate exact-fixture adapter; ordinary broker cannot merge. |
| 4: investigate | Complexity assessment, four research perspectives, sourced proposal and independent review, ready_for_decision. Git, AK DEV and Jira SHARED evidence have native provenance. Operator decision acceptance and paused delivery-graph handoff are verified. | Product Jira export/workflow configuration. Idempotent service graph export is verified; no investigation directly dispatches delivery. |
| 5: operations | Fixed policy/model variants, token/job/time budgets, current-head quality gates, normal manual commands, native preflight/evidence inspection and reviewed bundle updates. | Generic webhook inbox/replay, billed-USD enforcement, external reviewer/waiver configuration, operational monitoring and deeper boundary scenarios. |

## This audit closes normal operator gaps

The remote-only operator now exposes `preflight`, `mcp-preflight` and `evidence`
using existing installed native actions. It observes the original receipt rather
than recreating a request. Ticket status includes PR/head/base, current-head CI
snapshot and compact independent review/validation evidence. It never returns
raw worker logs as status and never grants execution or Jira/merge authority.

Basic service evidence is reused, not replayed. The audit's machine report records
current native preflights and unchanged investigation sessions separately from
older accepted delivery proofs. Fresh reading of an old investigation is not a
source refresh; evidence freshness remains visible.

## Next implementation decisions

The next product slice must define project-specific Jira write/transition and export
policy. Service graph export is already verified in DEV. Person-authenticated decision
acceptance and paused graph admission are now implemented. A product epic
also needs a selected integration/final-PR strategy and repository-specific
review policy. Keep PR-only delivery until merge authority is explicitly granted.

Before unattended multiple-writer operation, resolve database/artifact ownership
and implement/prove those transactional semantics. Current serialized SQLite,
external signed checkpoints and automation fences are deliberate DEV architecture;
they are not proof of the originally proposed PostgreSQL coordination layer.

Automation activation and pilot selection remain owner decisions. The next testing
iteration can deepen interrupted writes, lease races, limits, webhooks and late
results. This audit does not add another effort or fault-injection campaign.

[Verified decision-to-delivery handoff](DEV-DECISION-HANDOFF.md): native v16,390CI tests/Ruff, no new paid stage.


### DEV manual shutdown

Basic public ticket/epic cancel/drain is implemented; [service evidence and limits](DEV-CANCEL-DRAIN.md).
Queued controls and [active native shutdown](DEV-ACTIVE-SHUTDOWN.md) are now verified.
The next step is bounded manual pilot selection when requested; no added basic technical phase.
Schedules remain paused; no effort calibration or product pilot.
