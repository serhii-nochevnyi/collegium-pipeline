# Jira workflow projection: first usable slice

Status: implementation in progress after PR34 acceptance and merged operator PR35.
Purpose: close full-SPEC A01's missing Jira projection without making a green
PR equivalent to Jira Done or rerunning implementation after a tracker error.

## Recon and verified API constraints

Current Jira intake (`jira_epics.read_ticket`) retains immutable issue ID but no
workflow projection. `jira_export` is an explicit approved-graph create/link flow,
not status projection. Reuse its MCP result normalization and native person/action
checks where applicable; keep its historical service export policy unchanged.

Atlassian v3 transitions are actions with their own ID, distinct from target
status ID. Read permitted transitions before choosing an action. Required screen
fields need `transitions.fields` discovery; no matching permitted transition is
not permission to guess a transition by name. `getJiraIssue` supports `expand`
and `view=full`; its DEV connection already has a read ceiling for this primary
tool. Verify the DEV tool schema before connecting the new call. A primary read
can request project/status/updated and expanded transition metadata; an unavailable
field/view must produce a capability gap, not invented metadata.

Primary references consulted through Context7:
https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/#api-rest-api-3-issue-issueidorkey-transitions-get
https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/#api-rest-api-3-issue-issueidorkey-transitions-post

## Implementation contract

1. Explicit versioned projection policy: cloud, repository, immutable allowed
   projects, supported run-state mapping, target status IDs and transition IDs/
   allowed starting statuses. No defaults containing a real product status/Done.
   Unknown/missing configuration is actionable needs_configuration, not activation.
2. A normal read-only preview binds canonical task/run/revision and source issue
   ID, key/project, current status/update, desired target and permitted transition.
   Exclude issue descriptions/comments/raw connector output. Preview starts no
   worker and performs no tracker write; do not confuse it with authority to apply.
3. Already-at-target is a no-op. Wrong issue/project, human completion/conflicting
   status, unavailable transition or required unsupported screen fields is a visible
   conflict/gap. Preserve the native run and original implementation result.
4. A later apply stage must use separate explicit write permission and stable action
   identity. Save intent before call, reread/readback and reconcile unknown writes.
   Projection failure never resets ticket implementation/review/CI. A read-then-write
   Jira flow is not an atomic compare-and-set guarantee; don't claim it is.
5. Wire preview into the normal operator/controller path, preserve historical
   configs/digests and old receipts, rebuild the reviewed DEV package and verify
   a basic non-mutating service scenario. A concrete service mapping and capability
   check precede any live transition request; product workflows remain untouched.

Use a few meaningful focused tests, source CI and independent review. Avoid another
edge/effort campaign. No product merge, PR895 action, PROD writes or resumed schedule.
