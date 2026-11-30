# Inline review — automatic long-start recovery

Supervisor retries an exited child only for explicit temporary/process-loss codes,
never policy exit2 or successful domain cancel/drain. Signal handlers propagate a
native cancellation without restarting delivery. Three child retries are bounded by
the existing native4200s and admitted3600s delivery deadline. No automation or
schedule is added/resumed and no local client drives a retry.

Running-origin import is explicit and limited to the same server-verified manual
start/native run. A signed witness proves a preceding child ended; executor retry
requires failed executor_lost attempt1 and current attempt2. Historical restore
checks stay strict by default. Independent read-first reconciliation reuses worker
intent/session/turn IDs and observes commit/PR markers/content before accepting
recorded effects. Unknown or conflicting outcomes remain blocked rather than
replayed. Control mailbox requests survive and get applied by the recovered loop.

Only the exact expiring DEV service task can inject faults. One-shot points are
stored independently in the signed control mailbox. Signed fixture markers permit
only local SQLite/artifact cache removal after child exit; other files/tasks and
all native/control identities are preserved. The normal pipeline has no crash flag.
Tests cover supervisor restart/witness/cache handling and same-run/executor-retry
checkpoint import without duplicate worker creation; existing recovery/controls
and bundle tests also pass. Live proof will exercise worker/commit/PR cuts in one
native run, then assert5 distinct role sessions,1 commit,1 PR, exact-head green CI,
no merges, no Jira writes, PR357 unchanged and22 DEV automations paused.

## Automatic recovery acceptance — 2026-11-30

Installed main v28 / MCP v7 / controls v3. One native start completed after
three child SIGKILL + SQLite/artifact-cache losses (worker, commit, PR). Three
independent restores, five role sessions, one commit, one open PR21, exact-head
validation/review/CI green. All 22 DEV automations paused. No Jira writes, effort
campaign or merge performed. Physical executor loss remains contract-tested only.
Evidence: reports/dev-automatic-recovery-verification.json and
docs/DEV-AUTOMATIC-RECOVERY.md. PR357 was externally merged by serhii-nochevnyi
at 2026-11-30T16:09:08Z (18:09 Kyiv); head unchanged, no merge by this task.
