# Decision handoff inline review

Reviewed source scope: immutable decision/graph mapper, native person/manual/attempt
verification, HMAC envelope, paused canonical import, CLI/cloud routing and recovery
origin classification. Existing quality/worker/broker/config pins remain untouched.
Approval is an application record, not a platform Inbox decision or new permission.

Four focused handoff tests pass: reviewed approval→paused import and repeat IDs;
session-origin refusal; changed graph/target rejection before admission; exact
preview and completed approval-run gating. Existing investigation-cloud8,
epic-cloud4 and working-profile4 tests pass, including installed-file routing.
Native CLI is local-only and excluded from the controller archive; both current
DEV controllers remain below256KB. Generic PROD-template size checks pass in
fixture builds; installed/generated PROD bundle is not changed.

Review confirms acceptance/commands/dependencies survive graph mapping; actor is
read from the server rather than supplied by the event. Import keeps dormant
claims and records source linkage inside the same transaction as paused admission.
A repeat does not create children or override a later manual pause change. Approval
stays terminal with no new model dispatch. Unknown/failed source runs remain gated.
No new edge/fault/effort campaign, Jira export, product task or schedule activation.

Full CI/install/native service proof remain to complete after source publication.
