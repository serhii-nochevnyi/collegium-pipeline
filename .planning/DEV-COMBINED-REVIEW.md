# DEV sync and normal epic review — complete

2026-11-29. Inline review and live normal-path acceptance. No fault/effort campaign.

- Sync500 correlated with DEV Loki SQL25P02. Existing unclaimed helper name
  collisions were isolated reversibly, original names/digests restored, then same
  resource IDs adopted through explicit installation claims. Normal sync works.
  Deployed rehearsal transaction error masking is documented; upstream code was
  not changed. No controller override, DB edit, duplicate resource or secret read.
- Validation checkout now installs the repo's locked dependencies via uv sync
  --locked and prepends its venv to PATH, preserving declared argv, pinned checkout
  and hashed log receipts. Actual corrected native validation exits0.
- Service-only one-shot dependency retry requires settled work, accepted original
  missing-Ruff failure evidence, exact fixture candidate/head and no started C or
  merge. It restores original A/B candidate evidence for fresh validation, retaining
  original roots/branches/commits/usage and all failed historical outcomes.
- Two focused regression tests plus relevant delivery/epic/bundle/recovery suites
  pass; final source CI46284953170 passes367 tests and Ruff. Installed v6 runtime
  bytes and original helper pins match the DEV bundle; worker pins unchanged.
- Original epic3aff1952-d495-4196-b31a-b25a4be9c906 is ready_for_acceptance.
  Three exact candidate commits/PRs; A/B actual parallel planning; C starts after
  both signed service merges on their combined SHA. All three child CI checks
  pass, followed by combined validation, independent review and exact-head CI.
  Main stays dbe5e20955dee07fab2a7bc9ab93aa0bcd1b0451.
- Read-only final verifier confirms all21 worker jobs are unique, completed and
  protocol-accepted on the private DEV connection. Historical failure verdicts
  remain failures; they are not relabeled as quality passes. Total2635661tokens.
- All10DEV/27PROD automations paused,18private pins each and PROD runtime intact.
  Authenticated DEV MCP remains separate pending OAuth; Git-only investigate
  proof is preserved. No pilot, Jira writes, main merge or repeated effort tests.

Evidence: docs/DEV-SYNC-RECOVERY.md and docs/DEV-EPIC-BASIC.md; machine receipts
under reports/dev-epic-basic-verification.json. Original private histories preserved.
