# DEV MCP investigation — prepared, owner sign-in required

2026-11-29. No live authenticated MCP result is claimed. Existing DEV single-task,
epic and Git-only investigation proofs remain preserved. All automation schedules
stay paused. No new paid investigation turns, effort tests or pilot selection.

## Prepared project-owned connections

In Collegium DEV, project collegium-pipeline-dev, Connections → MCP tools:

| Server | State / next step | Read-only ceiling |
|---|---|---|
| pipeline-ak-dev | Owner Sign in / Allow required | Six explicit knowledge reads |
| pipeline-grafana-dev | Owner Sign in / Allow required | list_datasources, search_dashboards |
| atlassian-rovo | Owner Sign in / Allow required | getAccessibleAtlassianResources, searchJiraIssuesUsingJql, getJiraIssue |
| langfuse-dev | Separate DEV LANGFUSE_AUTH required; optional follow-up | getHealth only |

Actual discovery refuses the first three before owner sign-in: AK/Grafana return
mcp_authorization_required; naming the exact Jira project connection returns
mcp_connection_not_usable. The connection chooser excludes an inherited server's
project OAuth row until its credential exists. The implicit Jira lookup falls back
to an inherited platform row, which is not used for project evidence.
Personal sign-ins happen in the console; no PROD credential is copied. The Grafana
platform descriptor has no OAuth although its upstream requires authentication,
so the explicit project OAuth descriptor uses the same approved DEV URL. Its
unused platform-backed project connection is recorded as unavailable, not reused.

## Ready for authenticated acceptance

DEV Grafana names are explicitly recognized as DEV in the evidence policy. Existing
MCP request-set validation still rejects unreviewed names before any call; the
negative fixture now uses an actual unreviewed name. MCP21 + bundle30 tests pass,
and Ruff checks pass. Pending sources have zero granted tools and do not enter
the manifest's active connections or the investigation capture catalog.

After sign-in, discover using the exact project connection, pin each input-schema
digest and exact server/connection/URL identity, rebuild the DEV bundle, publish
through the existing App source broker, show/apply the installation plan/hash.
Research workers retain private Claude pins and no raw external MCP access; only
the native investigation controller captures backend results via its attempt proxy.

The prepared read-only service compares an evidence table against a prose paragraph
for presenting MCP provenance. It uses actual AK DEV workspace metadata, Grafana
DEV datasource metadata and SHARED Atlassian resource metadata plus the frozen Git
protocol. It cannot infer backend health, PROD behavior or environment parity.
Run normal assessment/research/synthesis/independent review to ready_for_decision;
verify actual snapshot identities/digests/expiry and citations. Proposed ADR/tickets
remain inert. No Jira writes, product pilot, main merge or effort campaign.

Private unsubmitted operator/intake preparation: .local/dev-mcp-investigate-*.
The original Git-only root032fbe84-a081-43f4-9f72-0b9eaf5fb6c9 is not reused or reset.
