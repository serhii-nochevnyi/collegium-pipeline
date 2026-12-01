# Explicit pre-PR base refresh

Current task root156457a7... is blocked after source PR29 advanced main. Preserve
its candidate head0a65375, branch, source/task and frozen configuration. Add a
manual DEV ticket-only refresh-base operation accepting exact old_base/head/new_base.
Allow only a verified fast-forward base change disjoint from the exact published
candidate payload; reject overlap, unresolved launches/effects, shutdowns, epics,
PRs and ambiguous/truncated history. Settle only proven never-started workers.
Audit the old snapshot, invalidate quality, advance stage cycle and bounded
manual deadline, then return to validation, never implementation. Re-review the
candidate via Git three-dot diff; CI still gates its actual PR. Repeated same
refresh is idempotent. Verify focused cases and independent review, publish fresh
source PR, keep unmerged. A reviewed temporary DEV source branch is necessary to
complete the owner's authorized recovery; restore main after its eventual merge.
Automations paused; PR895/PROD/effort tests untouched.
