# DEV approved graph → Jira export — verified 2026-11-30

The installed DEV bundle v20 exported the approved service graph and repeated the
same export without duplicates. All 397 tests and Ruff passed in
[CI 46407549136](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46407549136).
Runtime source: 6f370589fb7df527225aef6681a50a0e8f21f8ad. Install plan SHA:
1c688ee7db229b3dc255994c7023246ad64eb7771c2be8992717c98b48f268d2.
Controller code.files: 254814 bytes, below the unchanged 256000 limit.

## Live result

| Graph node | Jira key | Immutable ID | Relationship |
|---|---|---|---|
| epic | [SNTEST1-250](https://pdffiller.atlassian.net/browse/SNTEST1-250) | 797537 | Epic in service project SNTEST1 / 16981 |
| A | [SNTEST1-251](https://pdffiller.atlassian.net/browse/SNTEST1-251) | 797538 | Task, parent SNTEST1-250, blocks B |
| B | [SNTEST1-252](https://pdffiller.atlassian.net/browse/SNTEST1-252) | 797539 | Task, parent SNTEST1-250, blocked by A |

One Blockers link (type10000), ID653938, was independently read from both ends:
A.outwardIssue=B and B.inwardIssue=A. A complete Jira marker query after the
repeated export returned exactly three issues, one per marker, with the same IDs,
parents and link ID. No existing project issues were edited or transitioned.
This shared Jira site is explicitly labelled SHARED; DEV refers to the Collegium
controller/environment, not to a separate Jira service.

Native completion run: run_1594b1bf2e76454f998ef4137533b9a3.
Separate repeated export: run_2c963a1f40d249ee9855460c4ff9b07b.
Both used installed code v20 and returned identical verified export records.
Final status run: run_3f0f6cea442d47d5b6be31ae2b2f7d1c.

## Identity and recovery

Original delivery root10a4d370-7f01-4072-83a1-519b9e3e87c4 stays queued/paused,
with children517bb9d8-a538-4ced-8dc9-be7f5f31eabe (A) and
ff6c25d7-3860-4c23-80a8-2ba2becb26c9 (B), tokens0. The graph/provenance and local
delivery identities were preserved; Jira mappings are separate export state.
Approval: 0b317d14d80d4bb1acbe99723c28efca716ee4e6c2e63393def7347c220d3576.
Plan digest: 148066d32810a89a53a62b4c91b1b29c5153fa0573e47be264e06316c27d6eaa.

Each issue/link intent is checkpointed before its write. Existing objects are
reconciled by marker, exact project/type/parent and immutable ID; dependency links
are checked by type and direction. An empty search after an ambiguous write never
permits blind create. Two original OAuth scope refusals were server-verified
against their latest checkpoint origin and retained as refused_create proofs.
When a successful create's reply/readback used a different MCP envelope, recovery
adopted the already-created Epic; it did not create a new graph or second Epic.
Atlassian structured issues.nodes/pageInfo and REST text projections (including
omitted empty links) are covered by focused normal-flow contract tests.

## Manual operations and access

The remote operator supports export-preview, export-jira, and reconcile-jira with
--lane epic --profile working --run-id ROOT. Export input is the exact
plan_digest returned by preview; reconciliation additionally names the native
denied_run. Only a definitive matching server-owned OAuth refusal allows a
pending create to become not_started. A timeout or ordinary error does not.
Each invocation uses a new receipt path; an existing path observes its original
native request instead of submitting twice.

A separate person-authorized project connection jira-export
(mcpc_a788f6c9df074d55811e691dde08b87e) holds the actual Jira write scope. Only the
controller's pipeline-jira-export need is bound to it, with getJiraIssue,
searchJiraIssuesUsingJql and executeWrite. Investigation remains bound to original
read-only connection mcpc_fae821ed5da54bfa85f70c1e1986d369; workers gained no writes.

This installed policy permits only the authorized service approval/project.
Product-target selection and broader project allowlists require reviewed policy;
workflow transition projection remains separate full-spec work.

All13 DEV and27 PROD automations remain paused. Eighteen private worker pins per
environment and historical broker/settings pins are unchanged; PROD runtime bytes
match. No paid worker turn, effort retest, product pilot or delivery execution.
Machine proof: reports/dev-jira-export-live-verification.json; raw private receipts
remain append-only under .local/dev-jira-export-*. Earlier blocked reports are
retained as historical evidence, superseded by this accepted live result.
