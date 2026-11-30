# DEV approved graph → Jira export

Implement a manual, person-authorized export on the installed working epic controller. Input is an existing paused delivery root with verified investigation_handoff; the frozen graph and local delivery IDs remain unchanged. Preview binds graph, approval and installed project policy digests. Service allowlist: approval 0b317d14d80d4bb1acbe99723c28efca716ee4e6c2e63393def7347c220d3576, Jira SNTEST1 (16981), cloud 3e1c0d80-f6e4-4767-ad1c-f06c182b0f93. Create one clearly marked service Epic, two Tasks and A blocks B (Blockers 10000). Epic required customfield_17324 = No (21342).

Grant the controller a separate bundle need pipeline-jira-export bound to the existing project Atlassian connection; investigate keeps its exact three read-only tools. No worker write grants. Persist/checkpoint each immutable intent before external writes. Reconcile issue IDs with exact project/marker/type/parent; check links by type, direction and IDs. After ambiguous writes, absence in search is not sufficient to retry. Repeat confirmed export must reuse all IDs and links without writes. Never resume schedules, delivery children or pick a pilot.

Verify focused normal/repeat/ambiguous-reply tests, full existing CI and bundle size guard; publish through DEV App broker, show exact sync plan/digest, apply, exercise installed preview/export/repeat and read back Jira objects. Record receipts and final readiness, paused count and PROD isolation. No effort tests or new paid worker turns.

## Reauthorization continuation

Add manual reconcile-jira for the single latest checkpointed create denied by the
native MCP proxy. Verify the signed checkpoint origin, exact failed native
person/manual export event and exact JSON HTTP403 insufficient-scope denial for
createJiraIssue. Retain an immutable refusal receipt, mark only that pending
intent not_started, then reuse the original plan/markers. No timeout, missing
search result or arbitrary failure permits retry. Exercise installed continuation
and a separate repeated export; verify Jira IDs, parents and one oriented link.

Completion: installed v20 service export/repeat verified with three stable issue IDs
and a single Blockers link653938. Final machine proof and paused/isolation checks
are recorded in reports/dev-jira-export-live-verification.json. No pilot or effort retest.
