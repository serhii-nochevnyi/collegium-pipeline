# DEV approved graph Jira export

Manual installed-controller export is being verified for the approved service A → B graph. It creates a marked Epic and Tasks in SNTEST1, preserves the local paused graph and children, and writes dependencies using the configured Blockers link type. Independent MCP need pipeline-jira-export is bound to the existing Atlassian project connection; investigate retains its read-only tool set.

Use the remote operator export-preview with --lane epic --profile working --run-id ROOT, then export-jira with the exact plan_digest input. Repeat the same export through a new receipt to reconcile and return the same objects. Existing receipt paths observe their original native run. Pending ambiguous effects never blindly retry creation.

The policy is service-scoped. External live result and final readiness will be appended after installation. Automations stay paused; no effort retest or product pilot.

## Installed result — 2026-11-30

Installed controller/investigate v17 from e392b42047a92a6ba4f3418b853769ef351042bc.
CI 46403713833 passed all 393 tests and Ruff. Install plan SHA:
14523601c3489f67adbbee9e0085fa8c0cff13b3e92ead25d0aa8df2451e34f1.
Runtime controller code.files = 253128 bytes (limit 256000).

The installed preview succeeded in native run run_8b80cfde26584c0eacbbd4fbe7d2ff8a.
Delivery root 10a4d370-7f01-4072-83a1-519b9e3e87c4 remains paused.
Plan digest 148066d32810a89a53a62b4c91b1b29c5153fa0573e47be264e06316c27d6eaa.
The live write run run_2f73b1da3c734e038db5ced71d558742 was refused on its first
createJiraIssue by the native MCP proxy: HTTP 403, missing OAuth scope
write:jira:agent-interface. No Jira IDs were returned, no Tasks/links were attempted;
independent Jira read also found no issue with the Epic marker. The explicit scope
denial is the evidence of no accepted write; empty search alone is not that proof.

**Live export and duplicate-free live repeat are pending, not accepted.** The
pre-write intent remains checkpointed. After the person reauthorizes the project
atlassian-rovo connection, reconcile this exact native denial before retrying the
same export. Do not erase the intent, admit a new graph, copy another credential
or blindly reissue create. No automatic retry loop ran after the denial.

Actual grants were read back: delivery has getJiraIssue,
searchJiraIssuesUsingJql, executeWrite; investigate retains exactly its three
read-only Jira tools and AK DEV tools. Both use existing connection
mcpc_fae821ed5da54bfa85f70c1e1986d369. All 13 DEV and 27 PROD automations stay paused,
18 private worker pins per environment are unchanged, PROD runtime bytes match.
No paid worker turns, pilot selection or effort retest.

Private receipt prefix .local/dev-jira-export-; machine result
reports/dev-jira-export-verification.json. OAuth sign-in is a person-console
operation: DEV → collegium-pipeline-dev → Connections → MCP tools →
atlassian-rovo → Sign in / Reconnect, approving Jira write access.
