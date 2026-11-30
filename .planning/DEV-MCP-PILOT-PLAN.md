# PDF-16315 manual Collegium DEV pilot

User authorizes one real Jira ticket to a green PR, schedules paused, no merge.
Canonical inputs found in /Volumes/KINGSTON/PhpstormProjects/pdffiller-mcp:
ADR-037,23-03-PLAN,23-CONTEXT, existing untracked ADR0067/runbook drafts.
Preserve that shared checkout and unrelated ADR index changes. The main publication
obligation remains open until a separate human merge and fresh-main verification.

User steering: create a separate pdffiller-mcp-dev project (prj_caa62a66bdaa4d0c83361be6be6bc7b1) and use shared platform/litellm.
Use a dedicated controller/checkpoint/broker and eight read-only delivery roles in its
own nested bundle. Keep the original project/installation/history intact; its unused
prepared objects stay paused and are not claimed/applied.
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
before any paid turn. The new project needs its own PIPELINE_CONTROL_KEY, created
by the person in the console and stored in that project Vault; values are never read.
Admit the fixed task and drive to reviewed green PR. Retain
all receipts, report actual limitations and required user setup (none currently).
