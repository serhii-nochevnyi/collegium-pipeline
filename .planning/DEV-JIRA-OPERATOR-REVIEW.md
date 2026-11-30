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
