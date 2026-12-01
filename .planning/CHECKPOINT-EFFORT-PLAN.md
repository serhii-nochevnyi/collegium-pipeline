# Checkpoint optimization and session-owned effort

Ticketless Shipyard bench in existing checkout; standing App-only publication to
PR1 and reviewed bundle plan/apply. Preserve dirty worktree, frozen admissions,
private PROD model connections, paused automations and no-pilot/no-Jira-write scope.

Measured native snapshot: 2,010,830 compressed bytes, 8,378,424 raw, 117 artifacts;
SQLite journal 3,928,064 bytes and metadata alone 1,362,075 compressed bytes. Transfer
changed 4KB journal blocks and new content-addressed artifacts, anchored to the
authenticated parent index. Keep original full snapshot SHA, HMAC, CAS, restore
schema and identity. Small deltas use one RPC; large ones remain bounded multipart.
Recover using verified local journal/artifact cache; missing data is fetched, never
trusted solely by hash claims. Validate reconstructed full SHA before import. Enforce
conservative aggregate-state staging admission below the observed 5 MB write limit.
Refusals leave the confirmed head readable and prevent external paid effects.

DEV0.290/Aranarium0.90 advertises session_effort. Add an opt-in same-session
continuation adapter with explicit effort, immutable message intent/idempotency key,
turn-correlated native pin/echo/process proof and continuity checks. Existing fresh
session acceptance is not relaxed globally. Check DEV A→B→same B at a new effort,
then return to the earlier effort and verify remembered context. User authorized
existing DEV LiteLLM for this diagnostic; PROD stays on private Claude variants.
DEV credentials remain origin-bound and are never sourced from PROD.

Target tests, inline review, green CI, concrete shown install plan and exact installed
audit precede manual native checkpoint cut/restore/replay. Reuse the completed service
root for storage-only fault testing: no repeated paid investigation stages. Report
actual transfer/call reduction, original worker/evidence identities and limits.
