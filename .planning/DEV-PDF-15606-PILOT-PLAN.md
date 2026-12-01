# DEV PDF-15606: one manual start to green Proposed ADR PR

Date: 2026-12-01. Real Jira ID 793039. PDF-16318 deferred.
PDF-16414 canonical repository is pdffiller/pdffiller-ai-assistant (the old
front-ai-assistant-module code has moved there). Its required live UI-stack
acceptance is outside the currently available Docker-free DEV base executor.
No PDF-16414 task start or candidate change was made.

## Admission and scope

PDF-15606 has no incomplete inward Jira blockers and no observed existing PR.
GitHub App contributor access passed for pdffiller/pdffiller-mcp.
Base: main at a475554e4084ad613eaf8466fc3fb537344f7186.
Local ADR-038 reserves 0068, so the source plan's execution-time numbering
precondition selects 0069. Allowed paths are the new Proposed ADR 0069,
ADR README and IMPLEMENTATION-STATUS ledger. No existing ADR changes.
Five frozen source documents and their SHA256 values are in the intake receipt;
content is delivered to workers as task requirements, not imported implementation.
Human ADR acceptance remains outside this PR-readiness pilot.

## Installed bundle

Source 2ee84c394e92fd1d8070264d6533fdab95d7c636 passed all444 source CI tests.
Installation ins_965f228bb8b847e79e0d1cd1d13c3aef owns three paused helpers.
Controller aut_61c38463238f40ff81d51955d83ddaca v2; code and helper pins verified.
Broker and checkpoint store are isolated from historical pilot admissions.
Existing QA/MCP project Vault control key is referenced without disclosure.
NPM_TOKEN remains proxy. No new credentials, schedule resumes or PROD writes.

## Acceptance

One POST start, native run run_112e95609bde4553871daf73af0681c5,
root 60ca9b5d-429e-4be1-a61a-847f360b8306. GET-only observation afterwards.
Require native validation and independent code review on the actual candidate,
then actual check and pdf-review statuses green on the final PR head.
The repository gate may grant its normal documentation-only exemption;
no pdf-review tool invocation is authorized or performed.
No operator candidate fixes/imports/tick/resume/finalize, no merge.
Evidence and terminal audit: .local/pdf-15606/ and reports/dev-pdf-15606-pilot.json.

## First-attempt failure and corrected admission

The first run failed before candidate publication. Native status confirms
1,732,033 observed tokens after plan/review/re-plan against a1,500,000 budget.
There was no commit or PR. This is a profile-sizing error and does not satisfy
the one-start acceptance criterion. Its receipts remain immutable.
A separate v2 controller/checkpoint namespace keeps that evidence intact and
uses an upfront10,000,000-token ceiling for the75,991-byte frozen input and
native review/repair loops. The existing pinned narrow broker is shared.
No task implementation is imported or edited by the operator. A v2 acceptance
run must independently reach green from one start; total task submissions
across both versions must be reported honestly as two, never as one.
