# DEV MCP investigation — authenticated bundle update

Exact project discovery now passes for pipeline-ak-dev (DEV,6 knowledge reads)
and atlassian-rovo (SHARED,3 read tools). Every offered input schema is pinned.
The project connection identities and upstream URLs are explicit; no inherited
platform connection or PROD credential is substituted.

The owner confirmed Grafana/Atlassian. Grafana's exact project connection still
returns mcp_authorization_required and is excluded from the basic live intake.
Its failed discovery is not backend evidence. Langfuse DEV still needs its own
LANGFUSE_AUTH. Unused and PROD sources remain explicitly unavailable.

The DEV bundle update gives only the native investigation controller the two
connections. Private Claude workers keep their existing bindings and no raw
external MCP grants. Controller-owned snapshots retain source/request/response/
schema digests, exact connection/server/URL, native attempt identity, bounded
coverage and expiry. DEV knowledge and SHARED Jira never imply PROD facts.

The read-only service compares an evidence table and a prose paragraph using
actual AK workspace metadata, Atlassian resource metadata and frozen Git protocol.
It makes no health, completeness or environment-parity inference from metadata.
Normal assessment/research/synthesis/independent review must reach ready_for_decision
before live acceptance is claimed. Proposed ADR and docs-only tickets stay inert.
No product pilot, Jira writes, main merge, effort or fault campaign. All schedules
remain paused.

Publication uses the existing DEV App broker and existing source PR1. Installation
requires the concrete server plan and its SHA before apply. Previous Git-only
investigation and service epic roots stay untouched. Final verification evidence
will distinguish authenticated discovery from actual controller-captured results.
