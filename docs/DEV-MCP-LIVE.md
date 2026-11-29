# DEV MCP investigation — verified on available sources

2026-11-29. Native root `d92cb7cd-d95a-42c1-92df-3a6fa78937e0` reached **ready_for_decision**
from the installed Collegium DEV bundle (investigate v8). Decision unapproved,
delivered=false; proposed ADR and 3 docs-only tickets remain inert.

| Admitted source | Environment | Immutable identity |
|---|---|---|
| docs/INVESTIGATE-MCP.md | Git revision | `c52c7ff558dfc9b9434a5e46dbcd037d5a94429a4468a0521035a798b88c7aaf` |
| mcp://pipeline-ak-dev/list_workspaces | DEV | `f126e9f5a0d103f4c20ab3299b7c4e5041756ed2f0b6cb815cdeb08e9d50f126` |
| mcp://atlassian-rovo/getAccessibleAtlassianResources | SHARED | `63ffd52412cc7ba55a4af02964a072813d467cec35689e1dad494e45748be0a8` |

The installed controller captured two actual MCP backend responses: AK workspace
metadata (DEV) and Atlassian accessible-resource metadata (SHARED). It used its
native attempt proxy and exact project connections; no caller-provided snapshot
or personal-key capture fallback. Nine offered tool schemas were pinned before
capture. Controller-native evidence reads revalidated stored snapshots without
new backend calls or paid model turns. The Git excerpt was independently matched
to its immutable blob and full-file SHA256.

All 7 stages pass in distinct private Claude sessions. Four research
perspectives ran with actual overlap; synthesis and independent final review bind
the exact admitted evidence/research/synthesis artifacts. Complexity is
complex (score5); observed usage is 2,401,817 tokens,
including cached input. Runtime/private model bindings are retained; no effort
calibration or interruption campaign was run.

The service compared an evidence table and a prose paragraph. Recommendation:
**Explicit evidence table**. Every summary/option/risk citation was independently
validated against the captured source IDs and DEV/SHARED labels. Metadata captures
prove only their bounded responses at capture time. No backend health, completeness
or DEV/PROD parity follows from them; raw backend responses are not published.

Runtime source `d48a834ad928a979f5db0ba12b93060a690e5074` passed
[source CI](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46309848849)
(367 tests/Ruff). Installation used shown plan
`1d9ee81ac280c4343970f3a300b8073a2444517a9934d460ccdcad39833b2e45`.
All seven managed automation bodies match the bundle. Native preflight verified
two exact connection pins and nine actual tool schemas; live capture is proven
separately by the admitted snapshots above.

Grafana's project connection still refused authorization after owner confirmation;
it supplied no evidence and remains outside this intake. Langfuse DEV still needs
its separate LANGFUSE_AUTH. PROD endpoints are excluded; no PROD credential was
copied and no failed read was treated as evidence.

All10 DEV/27 PROD automations remain paused;18 private worker bindings in each
environment and installed PROD runtime are unchanged. No pilot, Jira writes, main
merge, ticket export or new effort test. Prior Git-only investigation and service
epic results remain preserved. Local scripts submitted/observed native runs only;
the investigation engine did not execute locally.

Machine evidence: reports/dev-mcp-live-verification.json. Original private source
discovery, native runs, evidence excerpts and operation receipts are retained under
.local/dev-mcp-*; do not overwrite their admissions or publication batches.
