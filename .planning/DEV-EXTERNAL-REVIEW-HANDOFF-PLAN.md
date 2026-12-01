# DEV external review repair handoff

Extend the installed ticket controller with a person-started review-findings operation.
Bind owner-selected findings to the already validated/reviewed blocked PR head,
report digest and allowed paths. Admit one repair cycle, preserving root, branch,
PR, cumulative token/job/repair budgets and original started_at. A new bounded
manual deadline records the explicit handoff; repeat delivery never extends it.

Expose the operation through the remote operator and existing independent controls
and bounded supervisor recovery. Publish code into the existing source PR and
update the isolated review-gates DEV installation with unchanged settings/pins.
Verify one synthetic service task: code CI green/external review withheld, select
a deterministic finding, native fixer, fresh validation/independent review, same
PR green. Repeating the report must not create another repair, commit or PR.

No pdf-review invocation, PDF-16414 candidate change, effort experiment, merge,
PROD change or schedule resume. Keep all automations paused.
