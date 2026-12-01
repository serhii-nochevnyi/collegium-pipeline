# Repository acceptance gates after the QA pilots

The PDF-16316 pilot required only `build`; its native ready_for_acceptance did
not include the repository pdf-review gate. Operator review and repairs cannot
count as autonomous delivery. Keep frozen historical admissions unchanged.

Implement a small core change through shipyard bench: explicit external-action
checks must be a subset of required checks. A failed/missing permission-bound
review blocks acceptance without starting a code fixer or invoking the reviewer.
Ordinary failing build checks retain the current bounded repair path. Exact-head
successful external checks allow normal completion. Apply the same classifier to
ticket and epic acceptance. Existing profiles without the option keep behavior.

Verify the basic combinations (build green/review missing, review red, ordinary
build red, both green) and a delivery regression proving zero fixer launches while
external action is required. Do not replay old pilot admissions or mutate their
config digest. A new approved admission/profile is required to activate the
repository gate policy; global per-run pdf-review permission remains mandatory.
No merge, effort campaign, Jira write or automation resume.

This increment closes gate classification, not the full one-start acceptance.
Next use a bounded normal service flow and then a fresh owner-selected real task;
retain exact run/worker/commit/PR receipts and separate operator interventions.
