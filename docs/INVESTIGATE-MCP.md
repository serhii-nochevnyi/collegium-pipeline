# Investigation MCP evidence

The installed `pipeline-investigate` controller collects read-only MCP observations.
Its six connections pin exact project connection IDs, server IDs, HTTPS URLs and76
input-schema fingerprints in `config/investigation-mcp.json`. This catalog is separate
from historical execution settings; existing signed checkpoints and agent fingerprints
retain their configuration identity. Every new source binds the catalog digest.

| Connection | Evidence environment |
|---|---|
| atlassian-rovo (Jira and Confluence) | SHARED |
| ak-dev | DEV |
| ak-prod | PROD |
| grafana-prod | PROD |
| vmcluster-prod | PROD |
| backstage-prod | PROD |

SHARED identifies the Atlassian service, not the environment a ticket describes. A Jira
mention of PROD is not a measured PROD observation. Agents Knowledge environments name
the index queried; a document can discuss other environments. Review must distinguish
source provenance from what a document says. Explicit comparisons cite both environments.

The existing Grafana/VM/Backstage DEV endpoints and Langfuse DEV remain unavailable;
Langfuse PROD still needs project credentials, and GitHub MCP needs OAuth configuration.
They stay outside grants. No DEV/PROD or service substitution is performed.

## Capture and inspect

A normal `prepare` intake may add `mcp_sources`; `sources` may be empty when MCP is used.
Each MCP request supplies exactly these fields:

```json
{
  "connection": "ak-dev",
  "environment": "DEV",
  "tool": "list_workspaces",
  "arguments": {},
  "selector": "",
  "line_limit": 80,
  "max_age_seconds": 3600
}
```

`selector` is an RFC6901 JSON pointer into the returned value (`""` selects its root).
Text content blocks are decoded as JSON when valid, otherwise retained as text. Strings
render as their original lines; structured values render as canonical indented JSON.
The first `line_limit` lines form the explicit excerpt. Coverage records its total lines,
whether the excerpt covers the selected value, and that upstream completeness is not
asserted. Selecting a page/part never establishes that all backend data was retrieved.

A capture refuses unknown connections/tools, mismatched environments, missing/extra
argument fields, changed schemas, tool errors, missing selectors, nonfinite JSON,
responses above256KB and excerpts above16KB. The combined Git/MCP excerpt catalog is
limited to48KB; at most16 MCP requests and200 lines per excerpt are allowed. Choose
narrower server queries/selectors instead of silently truncating a response.

The controller checks its own paused automation grants and server URLs before and after
capture. It checks project connection and native tool schemas before using a connection.
Calls use platform-generated `lap_mcp` stubs and the native attempt key. There is no
personal-key or direct backend-credential fallback. Authentication errors never become
source facts. Upstream exception text is not printed as it can contain sensitive data.

Each full bounded result is stored as a content-addressed artifact in Collegium state,
with exact request, schema/catalog digests, connection identity, native automation/run/
attempt identity and capture interval. The source references that artifact and includes
response/argument digests, selected excerpt and expiry. These snapshots are not shipped
to the bundle's Git repository. Source status lists metadata/digests rather than payloads.

Use managed events on the installed investigation automation:

```json
{"action":"investigate","operation":"mcp-preflight"}
```

This verifies scope and live tool schemas without starting an agent or capturing a tool
result. To inspect one admitted excerpt without a paid turn:

```json
{"action":"investigate","operation":"evidence","run_id":"RUN_UUID","source_id":"SOURCE_DIGEST"}
```

`evidence` returns that source and its excerpt, not the full upstream response. It refuses
a source outside the selected run. Normal `prepare` captures the tool results; an identical
admitted intake reuses its frozen catalog before contacting MCP again. Changed requests
require an explicit new intake identity. Before admission, an interrupted read may be
repeated: it has no backend write or paid worker and no accepted evidence is replaced.

## Citation and decision gates

A fact referencing MCP must explicitly label its exact sorted environment set. Each
reference also labels the environment of its particular source:

```json
{
  "text": "A fact supported by the selected captured lines.",
  "environments": ["DEV"],
  "citations": [{"source_id":"SOURCE_DIGEST","start":2,"end":2,
    "quote":"exact captured line","environment":"DEV"}]
}
```

A comparison may use `environments:["DEV","PROD"]` only when its references actually
cover both. Missing/wrong/duplicate environment labels, altered quotes or absent source
IDs fail validation. Legacy Git-only citations retain their existing shape. Mechanical
checks verify identity, integrity, line bounds and labels; independent review assesses
whether evidence supports the interpretation, temporal claim and comparison.

The controller rechecks source artifacts before dispatch. Expired evidence blocks any
new worker and retains/drains original pending identities; explicit new intake is required
to refresh. Status exposes `evidence_fresh` and source expiry: `ready_for_decision` describes
acceptance at the recorded snapshot time, not an unlimited claim about current PROD.
Snapshots and their raw artifacts are included in the existing signed recovery journal.
Automation schedules and stored execution/write switches remain disabled. ADR/tickets
remain proposals; capture grants no Jira export, merge or deployment authority.

## ADR-0077: session-owned effort migration

[ADR-0077](https://github.com/airslate-common/litellm-acp-platform/blob/main/docs/decisions/0077-a-session-has-its-own-effort.md)
was reviewed at blob `fcad33e069240550dd1e244252b56c77298f2a07` (accepted2026-11-28).
The live runtime currently does not declare `session_effort`; acceptance of the ADR
is not evidence of a deployed API. This bundle keeps its pinned private-Claude variants
and first-tool process proof. It sends no unsupported effort field and changes no agent
default. MCP snapshot identity and DEV/PROD validation do not depend on the future API.

When both platform/runtime halves are deployed, the next migration must:

1. Gate on live `session_effort:true`, harness support and the deployed API contract.
   Set session effort at creation or between turns; a retry is the next message in the
   same role/model session. No rejected per-turn/task override route is introduced.
2. Keep model/role/root/source identities and independent review sessions separate.
   An effort-only raise may reuse its session; a model switch still needs its own bound
   model. Changing session effort must never alter shared provider-agent metadata.
3. Replace the current fresh-single-turn acceptance contract deliberately: correlate
   each turn/trace, checkout, result and usage to that exact turn, preserving idempotency
   and signed recovery. Do not weaken the existing one-turn gate before these tests pass.
4. Distinguish requested effort, pinned `config_overrides.effort` and the applied
   `session.status_running.effort` echo. A missing/conflicting echo, including an old
   supervisor, must not be reported as applied effort. Keep process proof as corroboration.
5. Treat `conversation_lost` as a failed context-continuity assumption, requiring explicit
   recovery/replan. Process restart retains the sandbox, not background tasks or MCP
   processes. Existing controller-owned evidence artifacts remain immutable.
6. Preserve effort across turns as ADR0077 specifies; any lowering is an explicit pipeline
   action, not an assumed reset. Retries must not join an open turn at another effort,
   and a resend under an existing idempotency key must retain its original pin.

This is the migration contract, not an enabled dynamic-effort implementation. Its live
acceptance must cover low→high in the same session, applied echo, busy/queued turns,
resend/restart recovery, unsupported harnesses and context loss before reducing variants.

### Citation presentation index

New jobs receive `context.citation_lines`: each immutable source ID maps to exact line
numbers, quote strings and whether the line is nonblank/citable. This is a derived view
of the captured text, not another source or an altered snapshot. Blank Markdown lines
retain their offsets. Existing in-flight jobs keep the exact packet they were admitted
with, after all non-presentation fields are checked; an upgrade never rewrites their
prompt or bypasses the quote validator.
# Manual recovery diagnostic

Checkpoint uploads prune an unreadable older generation before accepting new chunks.
The confirmed head remains readable throughout a partial or abandoned upload; at most
two data generations coexist. A live platform write returned `state_too_large` at
5 MB despite a configured 50 MB state budget. This retention fix reduces peak state;
full snapshot size and serialized transport remain operational limits.

Frozen admissions retain their original store pins. The client recognizes exactly
the reviewed retention-only script (`914619ee…`) as compatible with the old script
(`b05eae08…`), reconstructs and verifies the full legacy source hash, and checks the
original binding digest with every other file, owner, target, grant, trigger and status
unchanged. Other source changes remain refused. Native plan/apply and exact installed
file comparison still verify the actual new script; compatibility is not a repin.

Worker packets include controller-derived `citation_examples` beside `citation_lines`.
Git-only claims omit `environments` entirely, including an empty list; MCP-backed
claims carry the exact source labels. Both forms have valid captured examples.
Upgrades retain already-admitted packets and validate every existing derived view.

The installed lane also accepts `recovery-hold` with `run_id` and explicit
`live:true`, exclusively for text source identity
`investigate-mcp-recovery-service-v1` or its explicit corrected protocol test
`investigate-mcp-recovery-service-v2` after accepted assessment and before any
research job exists. Product identities, paused runs and repeated cuts are refused.
The controller uses the normal research engine and independent signed checkpoint
store. After the second successful native prompt it prints
`COLLEGIUM_INVESTIGATION_RECOVERY_CUT` with the two session/turn IDs, then withholds
the second acknowledgment for 120 seconds. Cancel that exact automation run at
the marker. If not cancelled it fails conservatively; it never acknowledges a
simulated successful tick. Resume with ordinary `tick`, which reconciles the lost
attempt and original native request before dispatching anything new.

Investigation status includes metadata-only `recovery_receipts` binding restored
checkpoint digests to original automation/run/attempt identity. Raw MCP payloads,
credentials and result bodies are not part of those receipts. Native interval
overlap must be measured separately; a parallelism limit or two admissions does
not prove concurrent execution. All automations remain paused during manual tests.

