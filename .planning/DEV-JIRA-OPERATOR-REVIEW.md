# Inline DEV manual control review

- Canonical events remain unchanged through the cloud fence. Ticket control is
  included in both history classification and checkpoint-origin validation.
- Ticket admission uses intended execution digest, the existing signed checkpoint,
  owner identity, native run/attempt fence and immutable task identity. No model
  calls or repository writes occur. Pause is checked before capacity/dispatch.
- Remote-only client has fixed DEV origin/project/controllers, requires paused
  automation and exclusive receipt creation, and never reposts an existing receipt.
- Jira preview is read-only, verifies immutable issue identity and rejects Epic
  through the single-ticket path. Epic reader retains pagination/dependency checks.
- DEV mapping changes only the DEV policy. Existing diagnostic fixture policy
  retains jira=null and prior fixture admissions; PROD config/runtime untouched.
- No effort, model, budget or worker MCP grants changed. No extra edge campaign.

Native installation/control acceptance and real Jira preview remain to verify.
Basic working-broker limits remain explicit; this iteration does not authorize a
product pilot or expand GitHub write ceilings.

Native v9 found and fixed a normal operator integration issue: epic status used
plain JSON while the client expects the explicit result marker used by the other
operations. Status now emits COLLEGIUM_EPIC_RESULT consistently. First queued
service roots and receipts are retained; no replacement admission was created.

Real read-only Jira previews found ordinary data gaps: an empty completed epic,
and another with eight children, one missing requirements. Admission remains
strict. Preview now returns safe structured empty_epic/missing_requirements
validation, counts and issue identity, without exporting full requirements.
Valid previews return compact identity/digest/dependency summaries. This is source
validation, not selection or admission of a pilot. No Jira content is published.

Native v10 verification complete: epic status marker passes; same root and child
identities retained after repeat start. Ticket controls pass. Existing reviewed
investigate returns unchanged7 stage evidence/usage, no model replay. Jira native
single preview valid; eight-child epic reports missing_requirements safely.
Cloud and GitHub scope preflight pass. Exact seven code file sets and private pins
verified; all schedules paused. Full product write profile/pilot stays deferred.
