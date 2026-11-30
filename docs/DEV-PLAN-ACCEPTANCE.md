# DEV pipeline against the general plan

Assessment date: 2026-11-30. Scope: basic service acceptance in Collegium DEV,
manual operation, paused schedules and the owner's private Claude connection.
The original [SPEC](../SPEC.md) is a proposed full product, not a claim that all
its capabilities have been delivered. [The implementation plan](IMPLEMENTATION.md)
now separates this accepted DEV baseline from remaining product work.

## Basic acceptance and retained evidence

| Basic flow | Evidence and practical limit |
|---|---|
| Installation, control key, workers and scoped GitHub App | Eleven managed automations, eighteen pinned private workers; project Vault key verified by a native read-only preflight. All fourteen project automations remain paused. |
| One working task to PR | [PR14](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/14): actual red Actions, one repair, fresh validation/independent review and green Actions; ready_for_acceptance. Fixed text service task, not a Jira pilot. |
| Working epic A/B → C | [PR17](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/17)/[PR16](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/16)/[PR18](https://github.com/serhii-nochevnyi/collegium-pipeline/pull/18): actual overlapping work, C after both accepted merges, independent combined validation/review and exact-head green CI. Merge authority is confined to the fixed isolated service base. |
| Investigate | Root d92cb7cd-d95a-42c1-92df-3a6fa78937e0: assessment, four perspectives, synthesis and independent review in seven distinct sessions; ready_for_decision with Git, AK DEV and Jira SHARED evidence. Decision remains unapproved. |
| Manual admission/control | Ticket, epic and investigate start/status/pause/resume retain their original IDs. Repeated admission does not launch additional work. Admission/control and schedule activation are separate. |
| Operational preflight and evidence | Standard remote operator now exposes working, epic/Jira, investigate and MCP preflight plus admitted-evidence retrieval. Native receipts contain structured results; these commands do not enable execution, refresh findings or start agents. |
| Useful ticket status | Head/base/PR, attempts, token use, bound validation/review and the last observed CI for the current head are shown without raw worker payloads. Status is explicitly a stored snapshot, not a new GitHub acceptance decision. |
| Durable state | Signed checkpoint/reconciliation is retained across native ticks; existing deduplication and recovery reports are reused. Earlier intentional crash/5 MB campaigns ran on the historical PROD installation; no new DEV fault campaign or PostgreSQL multi-writer proof is claimed. |

Completed live roots were not replayed in this audit. Evidence reuse is recorded
in reports/dev-plan-acceptance-verification.json with report hashes and fresh
native preflight/status/evidence receipts. Re-reading an investigation does not
refresh its source timestamps: use its returned evidence_fresh flag and captured
revision before approving or acting on a finding.

## Original acceptance criteria A01–A20

`DEV live` means the named service flow has actual native receipts. `Contract`
means implementation and focused tests, without a new production/concurrency
claim. `Partial` and `Deferred` retain real gaps in the full specification.

| ID | Current evidence | Remaining full-spec work / boundary |
|---|---|---|
| A01 | Partial: live Jira read/mapping and working task→PR are individually verified. | A chosen real Jira ticket→PR and workflow transition projection are not accepted; Jira workflow transition projection remains unimplemented; service approved-graph export is verified separately. |
| A02 | DEV live: A/B overlap; C starts after both accepted isolated merges. | Product graph/repository selection and activation await the owner. |
| A03 | Contract: DAG cycles, missing dependencies, empty graph and repository/scope validation; live missing-requirements Jira preview reports its validation code. | No new invalid-input campaign. A valid product Jira epic admission remains deferred with pilot selection. |
| A04 | Contract: shared canonical ticket identity and capacity across standalone/epic admission. | No PostgreSQL multi-writer or simultaneous distributed-controller proof. |
| A05 | Contract + DEV live parallelism: scoped path/resource serialization and serialized signed service merges. | Wider competing-writer/resource-contention exercises belong to the next iteration. |
| A06 | Historical native recovery + current checkpoint contracts; DEV manual repeated admissions preserve IDs. | Earlier GitHub commit/PR crash proof is explicitly historical PROD, not a fresh DEV fault drill; unknown outcomes stay reconciling. |
| A07 | Contract: fenced ownership and stale-result rejection with held unresolved claims. | Distributed lease/termination stress proof is deferred. |
| A08 | Contract + DEV live: validation/review/Actions are bound to the accepted head/base. | Broad changed-base and stale-callback campaigns are deferred. |
| A09 | DEV live: PR14 red→one bounded repair→fresh validation/review→green. | No repeated escalation/effort campaign in this iteration. |
| A10 | Owner-accepted existing model/effort proof; current private agent pins remain unchanged. | The initial Codex table was a proposal; the owner subsequently authorized private Claude and DEV. Effort is not retested. |
| A11 | DEV live independent plan/code/integration reviews and enforced current CI; schedules and writes cannot self-enable. | Repository-specific external reviewers and device/manual-check policies are future configuration, not universally certified gates. |
| A12 | DEV live: sourced proposal, person-authenticated decision, paused approved-graph handoff and Jira Epic/Tasks/dependency export; a separate repeated export preserves exact IDs, with independent Jira readback on v20. | The installed export policy is service-scoped; product project/type/field allowlists require reviewed configuration. |
| A13 | Contract + normal service failure evidence: blocked child/descendant propagation, accepted sibling work retained, separate combined integration gates. | No new induced-failure campaign. |
| A14 | DEV live ticket/epic cancel/drain with six actually active workers: interrupted runtime proof, natural drain, held/released capacity, discarded late plans and replay without new stages. [Evidence](DEV-ACTIVE-SHUTDOWN.md). Pause/resume/status/restoration evidence retained. | Distributed cancellation/interruption races and broader fault campaigns remain next-iteration work. |
| A15 | Deferred: authoritative polling/checkpoint reconciliation is used today. | Generic durable webhook inbox, out-of-order replay and provider rate-limit campaigns remain later work. |
| A16 | Contract + DEV live usage: token/job/time bounds and immutable admission; flags remain disabled. | A hard USD ceiling is not enforced because the gateway does not expose authoritative billed costs. |
| A17 | Contract: strict schemas, immutable scope/config and explicit coordinator write gates treat issue/tool text as data. | A comprehensive adversarial prompt-injection campaign remains deferred. |
| A18 | DEV live repeated manual admission/status retains canonical roots and investigation sessions; service commit/PR receipt counts remain exact. | Wider completed-run/recovery replay campaigns remain next-iteration work. |
| A19 | DEV live read-only preflights verify Vault control access, worker pins, App broker, Jira and permitted MCP schemas without paid agents. | No external production database capability is claimed. |
| A20 | DEV live: accepted combined head is published as final PR19; its own PR/head-bound workflow is green and native v21 records ready_for_acceptance. Re-entry retains one PR; it remains open/unmerged. | The installed policy uses an isolated service target. Product integration/target configuration and owner acceptance remain explicit; automatic final merge is not granted. |

## Remaining work, in order

1. Keep this basic acceptance baseline paused and review the owner's intended
   first product workflow when requested. Selecting a pilot, activating product
   execution and Jira writes are separate owner decisions, not bugs to auto-clear.
2. Complete product-level Jira workflow projection and configure approved project
   allowlists when requested. Approved graph → Jira export with stable markers,
   parents, dependencies and repeated native execution is verified in the service
   project; it does not authorize product tasks or status transitions.
3. Configure product epic integration/final PR targets when requested; complete explicit retry policy,
   and repository-specific external/manual review configuration as needed.
4. Before unattended/multiple-writer use, choose the durable database strategy and
   implement/prove its transactional semantics, webhook inbox and operational
   monitoring. A serialized signed SQLite snapshot is not PostgreSQL evidence.
5. Optional Grafana DEV and Langfuse DEV need their own working credentials/tool
   grants. They remain excluded from accepted investigation sources; PROD sources
   are not substitutes. No approval or sign-in is bypassed.
6. In the next iteration, deepen race, interruption, limit, stale-result and
   injection coverage. Do not reopen effort calibration or replay paid basic
   service flows merely to produce newer timestamps.

[Current readiness](DEV-READINESS.md), [manual commands](DEV-MANUAL-OPERATOR.md),
[working ticket evidence](DEV-WORKING-LIVE.md),
[working epic evidence](DEV-WORKING-EPIC.md),
[MCP investigation evidence](DEV-MCP-LIVE.md).

## Historical basic audit closure (v15)

The basic operator gaps above pass385 CI tests/Ruff and twelve native read-only
requests. Updated controller/investigatev15 are installed; ten managed code sets,
all paused statuses and private/helper pins were verified. The historical
investigation retains the same seven sessions, evidence and proposal across the
update. Current GitHub reads confirm the accepted service PR heads/green checks
and the combined integration revision. No paid stage or product admission was
replayed. Full-spec completion remains false.

Current optional checks report mcp_authorization_required for Grafana DEV and
mcp_connection_not_usable for the saved Langfuse DEV project pin. They are explicit
external prerequisites, outside the accepted two-source investigation catalog.
No replacement platform/PROD connection or secret was silently selected.

Decision acceptance and approved graph handoff have since been verified in native
v16 using the existing Git-only service proposal: [service proof](DEV-DECISION-HANDOFF.md).
One paused epic/two children were admitted, repeated approval/import retained IDs,
and no new model turns or Jira writes occurred during that v16 stage. Jira export
has since passed the service scenario on v20: [live proof](DEV-JIRA-EXPORT.md).
Historical audit reports retain their original scope and are not rewritten.


## Ready for bounded manual pilot selection

The basic DEV service acceptance is complete through active ticket/epic cancel/drain.
Choose the first small task when requested, confirm its repository/path/Jira scope and
run it manually with schedules paused. No additional infrastructure phase is required
before selection. Full SPEC, unattended operation and broader fault campaigns remain
separate later work; no pilot was selected by this verification.
