# PDF-16315 — manual DEV pilot

The installed Collegium bundle delivered [PR #357](https://github.com/pdffiller/pdffiller-mcp/pull/357) to `ready_for_acceptance` on 2026-11-30. The PR is open, reviewable and unmerged. GitHub CI `check` passed on the exact head `a2d9b85e0082726880dc2eb34eff297682054f78` ([run](https://github.com/pdffiller/pdffiller-mcp/actions/runs/46443526682)).

## Project and installation

Separate DEV project `pdffiller-mcp-dev` (`prj_caa62a66bdaa4d0c83361be6be6bc7b1`), shared `platform/litellm`, platform GitHub App. Its own `PIPELINE_CONTROL_KEY` is stored in project Vault; no secret values were retrieved. Google Application and a private LLM connection are not needed for this pilot.

Installation `ins_c8cc86bf80cb4c0aa404b5325026e30b` follows `.github/lap/collegium-pipeline-dev/mcp-project`; applied source `c4866e4f2b03f58741aa25e4a47d44c35e7a0a35`, controller v3. Claim-time bootstrap overrides were replaced by the bundle source through a reviewed plan. Actual worker and checkpoint pins were refreshed before dispatch and then verified unchanged.

Eight read-only worker definitions and three paused automations are independently owned in this project. The original project and installation stay intact; its earlier unused MCP preparation remains paused. No source/main or target/main merge occurred.

## Result and evidence

Root `5088ed36-c33c-4df8-a141-1653d1ae8356` used five separate accepted sessions: planning, independent plan review, implementation, document validation and independent content review. Both reviews passed, with no blocking findings. The GitHub App broker alone created the candidate commit and PR; the local client only submitted and observed native manual runs.

Exactly three paths changed:

- `docs/adr/0067-continuous-external-mcp-verification.md`: accepted ADR, decision body exactly matches canonical local ADR-037.
- `docs/adr/README.md`: one added index row, zero deletions.
- `docs/workflows/continuous-external-mcp-verification.md`: current/planned capability separation, reruns, recovery, pause/quarantine and T-23-12 ownership.

All 73 relative links in these files resolve in the exact commit tree, independently verified by the operator. The installed worker link-check expression needs tightening in a later validation-profile revision; this pilot's link acceptance relies on the concrete tree scan plus independent content review, not that expression alone. One non-blocking review note remains for T-23-12: split current service PR checks from planned scoped external-suite checks in the trigger table.

Machine evidence: `reports/dev-mcp-pilot-verification.json`; native receipts, independent review and the link/body proofs are retained under `.local/mcp-project/`. Observed aggregate usage is 1,707,027 tokens (platform accounting, including cached input); it is not a cost estimate. No effort campaign was run.

## Remaining acceptance boundary

No merge, deployment, Jira transition or downstream unblock was performed. Target `main` remains `a475554e4084ad613eaf8466fc3fb537344f7186`. Default-branch publication and fresh-main verification remain pending a separately authorized human merge; PDF-16315 is not asserted Done. All three new project automations and all 17 original DEV project automations remain paused; all five worker sessions are idle.


## Existing QA PR observations

The QA controller admits the versioned `existing_prs` allowlist in
`config/dev/qa-pilot-ci/mcp-pilot-policy.json`. `adopt-pr` imports the exact
existing Jira/PR identity; `adopted-status` refreshes its observations. Both are
manually invoked while the automation remains paused:

```json
{"action":"mcp-pilot","operation":"adopt-pr","ticket":"PDF-16317"}
{"action":"mcp-pilot","operation":"adopted-status","ticket":"PDF-16317"}
```

This mode observes externally merged work. It checks the original implementation
commit and paths, equality of those files in the squash merge, presence in the
integration branch, dependency merge identities, and required build/pdf-review
statuses. It records `externally_merged_pr_observed`, not a newly delivered PR.
No executor, fixer, branch creation, commit, PR creation or merge is invoked.
The admission and binding persist in the existing checkpoint journal, and repeat
requests retain the same run identity. This is separate from the historical
PDF-16316 implementation admission; its frozen settings and broker pins remain.

PDF-16316 PR1604 and PDF-16317 PR1607 were merged by an external process at
07:34:17 and07:35:03 UTC on 1 December2026. Their canonical integration is
`feat/PDF-16314-continuous-external-mcp-testing`. PR1611 remains an alternative
draft with additional approval/provenance/locator safeguards; it is not asserted
redundant solely because the broad feature is integrated. Neither a merge nor a
pdf-review invocation is performed by this observation mode.
