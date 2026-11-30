# PDF-16316: DEV pilot result

Verified 1 December 2026. **Draft PR created; build and independent code review
passed. Overall repository acceptance is blocked by the missing pdf-review result.**

[PR1611](https://github.com/pdffiller/qa-pdffiller-tests/pull/1611) targets
`feat/PDF-16314-continuous-external-mcp-testing` in `pdffiller/qa-pdffiller-tests`.
Head: `c7b798bdf200129bcc19c8880bce418fa9e42ef5`.
Base: `46a9125aa7f4350ef8616cbbae5835e024cc072c`.
It remains open and draft, with three sequential commits and seven admitted files.
No merge was performed.

## Delivered and verified

The change adds the canonical MCP registry, the 164-row historical crosswalk
(75 family, 65 contract, 24 targeted-group rows), provenance and explicit blocked
ownership, per-lane/environment census, declaration ownership checks and regression
tests. Historical outcomes are distinct from deployed verification. `tsconfig.json`
adds `noEmit` to prevent TS5055 in the existing compilation workflow.

The registry bootstrap now aligns the default registry, scoped registry and auth
prefix with the locked Artifactory URLs, including port443. NVM uses `--no-use`
and the Node24 PATH persists across commands. Fresh dependency installation and
all three precommit/validation commands passed:

- Frozen dependency installation and `yarn ci:static` on Node24.
- `node --test scripts/mcp-external/coverage-registry.test.mjs`.
- `node scripts/mcp-external/external-case-ids.mjs --declarations-only`.

[GitHub build46529711923](https://github.com/pdffiller/qa-pdffiller-tests/actions/runs/46529711923)
succeeded on the exact final head. Independent review initially found three test
coverage gaps; the installed fixer changed only the regression-test file, reran
precommit, published the correction, and passed fresh validation and review.

## Installed bundle and operation

QA installation: `ins_cfc6ff3a656a4e97b4faa01cea90b3a7`, source
`e04a5f01e042fa1d8b6302ff4c74878e0edd6df1`.
Controller v20, control v16, broker v3, recovery v3 and registry-checker v5 were
audited against their installed files and worker bindings. The controller and
build workers use the offered large size. The source
[CI46523756415](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46523756415)
passed 436 tests and the lint/compile gates.

The successful final native run is `run_1179dbf209784cad880445e875810005`, on the
original admission `4b598468-ba8e-4697-aba8-7e88b48e8e92`. It resumed the original
validator by its persisted session and turn, then performed review, repair,
validation, review, PR creation and build observation from the installed bundle.
No local delivery controller published target commits or created the PR.

Operator maintenance was needed for registry setup, checkpoint compression and
decoded bounds, candidate input/export transport, immutable worker packet replay,
exact frozen-profile recovery and tool timeout handling. A controlled replan added
only `tsconfig.json` to the original six paths. Earlier failed/rejected workers,
usage, commits and recovery receipts remain in history. A read-only full export
was imported under exact SHA/provenance guards before normal independent gates.
The PR description was completed separately through the owner's GitHub CLI.
**One-start autonomous acceptance remains unconfirmed.**

Checkpoint storage retains its 4.5 MB guard; the decoded transfer limit is 64 MB.
A real 34,907,968-byte decoded checkpoint with all45 artifacts round-tripped at
1,244,460 stored bytes. The QA runtime uses bounded XZ to fit code.files limits.

## Remaining repository gate

The configured pipeline profile requires `build`, so its native result is
`ready_for_acceptance`. That result does not mean all repository statuses pass:
legacy status `pdf-review` is **failure**, with the message requiring
`/pdf-review:run`. The workflow named `pdf-review gate` itself succeeded while
publishing that missing-review status. CodeRabbit is skipped for this draft.

Global AGENTS.md explicitly requires separate permission before running any
pdf-review skill or command. Permission has been requested; pdf-review has not
been run by this assistant. No review marker or success status was fabricated.
This gate must be resolved before claiming an overall green PR. Future admission
should surface repository-owned review gates alongside the configured build gate.

## Preserved controls and evidence

All27 Collegium automations remain paused (18 main-project, nine MCP/QA-project),
with no active worker or native delivery run after the audit. NPM_TOKEN retains
proxy delivery to `artifactory.infrateam.xyz`, header `authorization`; its value
was not retrieved. No direct Jira write or PROD change was performed.

Machine-readable result: `reports/dev-pdf-16316-pilot-verification.json`.
Historical intake: `reports/dev-pdf-16316-readiness.json`.
Immutable run, install, export and recovery receipts: `.local/pdf-16316/`.
Active disabled admission settings: `config/dev/qa-pilot-ci/mcp-pilot.json`.
