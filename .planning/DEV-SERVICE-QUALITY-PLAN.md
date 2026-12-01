# DEV service validation delivery

Add opt-in service-quality profiles to existing main/review-gates DEV controllers.
Preserve all historical admission configs and registered recovery profiles.
Use locked Ruff lint, read-only formatting check, then tests; retain quality gates,
path authority and cumulative budgets. Select the explicit installed profile in
controller, ticket dispatch and operator with verified installed-settings digest.

Publish a fresh source branch/PR from main, pass CI and scoped review, install only
reviewed DEV code/profile changes. No merge is inferred for this new PR. Verify a
single native service start with controlled initial lint/format defects: validation
fails, fixer corrects them, fresh validation passes before independent code review,
and one PR reaches actual green CI. Preserve initial and corrected commits/receipts.
Automations remain paused, no PR895 action, no effort experiments or PROD changes.
