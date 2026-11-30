# PDF-16316: DEV pilot readiness

## Update: credential bound, QA bundle installed

The owner added project/NPM_TOKEN and configured proxy delivery to
artifactory.infrateam.xyz, header authorization. Eight separate QA workers
declare it; no secret value was retrieved. Installation
ins_cfc6ff3a656a4e97b4faa01cea90b3a7 is independently owned alongside the
unchanged MCP installation in the existing pdffiller-mcp-dev project.
QA controller v3, broker/recovery v1, control v2 are installed at source
5111eb184a835ee69045f84a097d2f77f3a7a1f5; source CI46474157676 passed.
The byte-for-byte code and binding audit passed; all26 DEV automations are
paused. Exactly one manual start was submitted:
run_e8089275cbe2476998b588001d95b673. Live acceptance is pending.
The original preflight below remains a historical snapshot.


Checked 30 November 2026. Decision: **not ready; no start submitted**.

## Verified prerequisites

- Jira PDF-16316 is T-23-02 and targets `pdffiller/qa-pdffiller-tests`.
  Its observed Jira status is In progress; no transition was performed.
- T-23-03 / PDF-16315 is satisfied: PR357 is merged into the MCP epic branch.
  A fresh clean clone at `c1c0e58445186aaa6e8e40ce714040fc8125ca41`
  contains accepted ADR0067 and exactly one ADR index link.
- The DEV project can use `platform/github-app` with read and contributor
  access to the QA repository. No additional GitHub authorization is needed.
- QA epic branch `feat/PDF-16314-continuous-external-mcp-testing` exists at
  `46a9125aa7f4350ef8616cbbae5835e024cc072c`.
- The local source plan, all 164 inventory rows and the three authoritative
  historical registers are present and hashed in the readiness report.
- No existing open PR or task branch for PDF-16316 was found at this check.

## Proposed scope

The disabled admission proposal is `.planning/DEV-PDF-16316-PROFILE.json`.
It is not an installed or executable profile. It permits only:

- `tests/data/mcp-external/registry.json`
- `tests/data/mcp-external/historical-crosswalk.json`
- `scripts/mcp-external/coverage-registry.mjs`
- `scripts/mcp-external/coverage-registry.test.mjs`
- `scripts/mcp-external/external-case-ids.mjs`
- `tests/data/mcp-external/qa-testops-reservations.json`

The PR base is the QA epic branch. The model connection remains shared
`platform/litellm`. QA AGENTS.md requires a **draft PR** and a successful
`nvm use` / `yarn ci:static` before a commit, plus the plan's two offline Node
checks. Its build workflow covers pull requests into the epic branch.
Unapproved TestOps IDs must never be invented: unallocated variants retain
explicit owners and blocked states as permitted by the plan.

## Blocking prerequisites

1. **Private npm access for DEV workers.** The QA lockfile requires
   `@pdffiller/flaky-reporter@0.0.3` from `artifactory.infrateam.xyz`.
   An unauthenticated HEAD request to its exact tarball returned HTTP401.
   The currently installed executor has no secret declarations; the project's
   visible Vault metadata lists only PIPELINE_CONTROL_KEY. A successful full
   install/static gate cannot be assumed. QA CI already references NPM_TOKEN,
   but GitHub Actions secret values are not available to the DEV workers.
   Supply an approved read-only npm credential through DEV Vault (for example
   NPM_TOKEN), then bind it only to QA workers for this registry. Never send
   the token in chat or substitute a control/API/LLM key.
2. **Independent QA admission and broker bindings.** Installed MCP controller
   v7 accepts only PDF-16315, its exact snapshot and three MCP documentation
   paths. Its workers and broker are scoped to the MCP repository. Install a
   separate QA scope, retain the MCP scope, configure draft PR publication,
   and verify the mandatory QA gates before starting. Do not widen the existing
   documentation allowlist or bypass its exact-task check.

After registry access is available, install/review the QA bindings and submit
one manual start to green draft PR. Keep all automations paused and do not merge.

## Evidence and side effects

Machine-readable report: `reports/dev-pdf-16316-readiness.json`.
Read-only access/checkout/installed-policy receipts: `.local/pdf-16316/`.
All 18 main-project and four MCP-project automations remain paused, with no
running native jobs. This check created no sessions, commits, PRs or Jira writes,
performed no merges and read no secret values. Target working checkouts were
not modified.
