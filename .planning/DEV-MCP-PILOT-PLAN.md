# PDF-16315 manual Collegium DEV pilot

User authorizes one real Jira ticket to a green PR, schedules paused, no merge.
Canonical inputs found in /Volumes/KINGSTON/PhpstormProjects/pdffiller-mcp:
ADR-037,23-03-PLAN,23-CONTEXT, existing untracked ADR0067/runbook drafts.
Preserve that shared checkout and unrelated ADR index changes. The main publication
obligation remains open until a separate human merge and fresh-main verification.

Use a dedicated controller/checkpoint/broker and eight read-only cloned delivery roles
in the existing DEV bundle. Keep historical settings, workers and checkpoints intact.
The same Delivery/NativeJobs/PRBroker pipeline owns planning, independent plan/code
reviews, document validation, candidate commit, PR and exact-head green CI.
Only the exact enriched Jira snapshot hash is admitted; only its root can tick.
The local client submits/observes native runs; no local controller or direct target push.

Allow exactly docs/adr/0067-continuous-external-mcp-verification.md,
docs/adr/README.md,docs/workflows/continuous-external-mcp-verification.md.
Pin meaningful document and link checks; no new npm/token dependency for worker-side
validation. Existing repository CI runs with its own existing GitHub credentials.
No product, workflow, actor, deployment, Jira transition, merge or PDF-review action.

Provision paused objects idempotently; package/claim/install through the existing
source App broker/PR1 after green CI and shown plan. Refresh post-claim agent pins
before any paid turn. Admit the fixed task and drive to reviewed green PR. Retain
all receipts, report actual limitations and required user setup (none currently).
