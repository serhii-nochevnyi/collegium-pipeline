# Installed MCP investigation verification

Verified on 2026-11-28 from installed source
`a59786b59269ed9eb1793fb368d63364eeff2ac3`: investigation controller v8,
delivery controller v29 and investigation recovery store v1. Code matches the bundle,
all 18 private-Claude agent bindings match and historical execution settings remain
unchanged. All 24 project automations are paused; packaged execution/broker flags are false.

[CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46192059504)
passes lint, formatting, compilation and 333 tests. Focused coverage includes 44
investigation tests and 29 bundle tests. It covers immutable MCP responses, URL/connection/
schema drift, exact quotes, DEV/PROD/SHARED labels, errors/limits, expiry, idempotent
admission, signed snapshot restoration and old in-flight packet compatibility.

## Native source capture and lifecycle

The native attempt-scoped preflight verified six connections and 76 tool schemas.
Seven real tool results were captured from the installed controller:

| Source | Label | Service observation |
|---|---|---|
| Atlassian | SHARED | Accessible Jira resources and a bounded pre-1970 issue search |
| Agents Knowledge DEV | DEV | Workspace catalog |
| Agents Knowledge PROD | PROD | Workspace catalog |
| Grafana PROD | PROD | Bounded datasource listing |
| VictoriaMetrics PROD | PROD | Synthetic `vector(1)` query |
| Backstage PROD | PROD | Disposable entity validation, without saving an entity |

Full bounded responses remain immutable artifacts in Collegium state. Reports contain
only hashes, metadata and counts. Environment labels identify the MCP/index origin;
catalogs and synthetic samples do not establish global resource health or DEV/PROD parity.

Service investigation `1fa959d9-1e4b-4f5a-b041-09cc0788e54f` reached
`ready_for_decision`. It investigated a documentation presentation question rather than
a product ticket. Assessment selected simple complexity. All four research perspectives,
synthesis and independent Opus review passed. The proposed ADR and documentation tickets
remain inert proposals: no human approval, Jira export, code change or delivery occurred.

Independent authenticated native observations verified all accepted stage process/model/
effort proofs and every citation. MCP citation counts were DEV 7, PROD 10 and SHARED 4,
covering all six connections. Applied variants were Sonnet low/high and Opus high through
the owner's private Claude connection. This verifies harness settings and served models,
not provider-internal reasoning.

Nine native turns include seven accepted stages and two paid citation corrections.
All 1,378,122 observed tokens, including cached and rejected usage, reconciled exactly once.
The controller did not weaken quote or environment checks. A derived citation-line index
was added after repeated Markdown counting mistakes; it preserves blank-line offsets.
The active synthesis retained its original packet during the v7→v8 update; the new review
used the index. No native session was replaced by that update.

Repeating completed prepare and tick preserved the original run, all nine session/turn
IDs, seven MCP snapshots and timestamps, all result/review digests and token count.
Neither replay captured new tool results or started a paid turn. A native request that
labelled `ak-dev` as PROD was refused before evidence admission. Metadata discovery by
the platform still occurs before automation runs; this is not a claim of zero network calls.

An earlier explicit service run remains terminal/blocked after malformed native JSON.
Its two paid turns and usage remain recorded. Invalid JSON/unknown launches are not
silently repaired or given a new identity. Read-observer interruptions resumed the exact
known controller run rather than submitting a replacement.

## ADR-0077 and remaining boundaries

[ADR-0077](https://github.com/airslate-common/litellm-acp-platform/blob/main/docs/decisions/0077-a-session-has-its-own-effort.md)
was reviewed at blob `fcad33e069240550dd1e244252b56c77298f2a07`. Live LAP capabilities do
not yet declare `session_effort`. No unsupported field or dynamic-effort API is enabled.
[The migration contract](../docs/INVESTIGATE-MCP.md) covers same-session effort changes,
requested/pinned/applied values, runtime echo, context loss, persistence and idempotency
before reducing immutable variants or relaxing the fresh-single-turn acceptance gate.

Six other catalog entries still failed discovery and remain outside grants, including
the remaining DEV services, Langfuse PROD and GitHub MCP. They never substitute for one
of the six verified sources. Auth/schema changes on declared connections can prevent an
automation from starting until the connection/catalog is reviewed.

This service did not demonstrate overlapping research turns. Bounded parallelism and
signed MCP crash restoration have fixture coverage; previous delivery/epic live tests
remain separate evidence. Token limits guard admission and are not a hard provider/USD cap.

Main remains `dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451`; source PR1 stays open. No
product pilot was chosen. All automations remain paused. Machine evidence:
[investigate-mcp-verification.json](investigate-mcp-verification.json).
