# Inline review — independently scoped QA pilot

The existing MCP snapshot/allowlist is unchanged. QA policy adds an explicit
repository binding while retaining exact Jira ID and task digest checks. Its
controller has no GitHub repository grant; only its pinned native broker has
contributor access, limited to the QA repo, epic base and six exact paths. Eight
read-only QA workers alone declare project/NPM_TOKEN, restricted in Vault to the
Artifactory authorization header. No secret value was retrieved or copied.

Opt-in pr_draft defaults false; the new QA profile alone requires a draft PR.
The broker creates it as draft, delivery skips ready transitions, exact-head
validation/review/CI and mergeability remain required. Whole delivery test covers
a repair cycle with retained draft status and no merge/ready mutation. Existing
57 delivery tests, 30 bundle tests and scoped pilot tests pass. Source CI is green
at 5111eb184a835ee69045f84a097d2f77f3a7a1f5 (46474157676).

QA full static validation remains mandatory alongside both planned Node checks.
The remote wrapper selects the repository Node version through real nvm (official
v0.40.3 commit pinned if installation is required), installs locked dependencies,
uses an ephemeral registry-scoped npm config outside the checkout, and removes it
on exit. Proxy placeholders, never credential values, are used in that file.
Validation captures exit codes and log hashes; the configurable command deadline
retains the original 120-second default for all existing profiles.

Initial claimed bootstrap definitions were explicitly replaced through a source
adoption plan, then actual agent/recovery pins were sealed and installed. Final
byte-for-byte audit verifies all four automation code sets and eight agent pins,
plus unchanged historical MCP configuration. Main DEV18 + project8 automations
are paused. Runtime source, installation receipts and preflight remain in
.local/pdf-16316/. Native run run_e8089275cbe2476998b588001d95b673 is the sole
manual start; live acceptance is pending and no green PR is claimed yet.

## Pilot findings and corrections

The first native start stopped because a valid final planner envelope had a prose
introduction. Final-envelope parsing now accepts that exact observed form while
retaining strict identity/revision/schema checks and rejecting ambiguous envelopes.
The original planner result was successfully parsed without another planner turn.
The planner used 1,943,987 accounted tokens, mostly cached reads; an explicit
person-started resume can record a bounded operational allowance without changing
the frozen task/config identity. The QA initial policy now records that same
10-million-token allowance automatically for future starts.

The first resume preserved that planner session and accepted an independent plan
review, then received a terminal empty implementation failure. No candidate, commit
or PR existed. Empty implementation failure now enters the bounded repair ladder;
the first retry uses the already pinned high fixer, then max only on another
observed same-cause failure, within the existing two-repair ceiling. An explicit
owner resume may recover this already-failed unpublished admission only when no
candidate, PR, changed head or pending child exists. Plans and reviews are retained.
A whole-loop test proves empty failure -> repair -> validation/review -> green.
The epic persistent-failure fixture now fails the fixer too, preserving its actual
assertion that exhausted children block descendants while siblings finish.

The native broker's draft check is now pinned in its scope. Frozen QA admission
compatibility admits only removal of that one reviewed draft-check edit plus the
new scope flag when recomputing the original approval digest; every other script,
target, permission and scope byte must match. Unrelated drift is refused. This
was checked against the actual frozen broker, and native scope tests prove draft
QA refuses ready PRs. Existing profiles retain the false default and strict pins.

All 424 local tests and Ruff pass after these corrections. The real Jira pilot
has not yet reached a PR; the initial one-start acceptance failed and must not be
reported as successful. A second explicit continuation is pending installation.

## Registry/candidate recovery review

Proxy delivery stays unchanged; direct HEAD already proves credential usability.
Registry correction preserves the full static/unit/declaration gate. Owner import
is scoped to the exact unpublished six-file admission and a pinned successful
remote precommit run. Failed producer remains failed; usage uses its original trace
rather than the later export turn. All later independent validation, code review,
draft PR and exact-head CI remain mandatory. Recovery digest prevents reimport and
state reset after publication. No merge path or scheduled start was added.

## Live registry and checkpoint peak

The proxy credential installed dependencies successfully (45 s), and the unchanged
candidate passed all three gates on the offered large build size. Small is only
512 MiB and standard 1 GiB; standard produced a concrete TypeScript heap OOM.
Large (4 GiB) is now pinned in QA build worker dispatch and its immutable intent.
After one target commit, checkpoint delta peak refused the next session before
creation. The full-upload fallback handles only a signed storage-budget refusal;
it retains the ordinary CAS, content digest and 4.5 MB guard. Temporary snapshot
VACUUM removes free pages without touching the live journal. Published review
context uses file hashes and the pinned checkout rather than duplicated text.
430 tests include a real signed-handler regression proving full fallback and
restore under the unchanged budget. No new worker, PR or merge at that cut.

## Long-history checkpoint encoding

A real saved checkpoint is 2,094,727 bytes with zlib and 469,368 bytes with XZ;
all 13 artifacts and the full 10,196,661-byte canonical payload round-trip exactly.
The decoder keeps legacy zlib support and bounds output at 24 MB and XZ decoder
memory at 64 MiB. The existing 4.5 MB storage guard, CAS and digests stay enforced.
The QA store upgrade is allowed under its frozen admission only for the exact
reviewed old/new binding digest pair; all other stores keep their prior encoding.
431 tests pass, including the real signed handler and legacy/full evidence roundtrip.

## Controlled replan and exact candidate transfer

The old task/config digest and repository head are pinned. The amended profile
can only add tsconfig.json, raise the explicit job cap, and update the matching
broker scope digest. All original workers must be closed and all actions settled.
The transition preserves usage, head, branch and any existing PR, archives the
previous delivery, and is idempotent. Previous checkpoint reads remain guarded by
the complete original digest. Producer export verifies its pinned script, head,
paths, UTF-8 bytes and all three check commands before returning SHA-bound parts;
the controller independently reads native tool evidence and rejects missing or
altered parts. Local tests cover the complete transfer and owner transition.
One-start acceptance is still failed; this is an explicit repair continuation.

## Input transport and decoded history bound

The real executor performed only its runtime probe and explicitly declined the
oversized bootstrap. Its original user packet was found in the harness-owned
JSONL file. The short bootstrap checks the payload SHA before execution; mutation
is rejected in the regression. Input recovery is limited to this exact closed
native run/session/job, no candidate/PR, unchanged base/head and existing approved
plan. It preserves plan, history and usage, closes the refused job, accounts the
read-only diagnostic separately, and advances the job key idempotently. The new
64 MB decoded bound does not increase the 4.5 MB persisted budget or decoder
memory limit. Actual compressed checkpoint evidence is retained locally.

## Complete export, no replacement of quality verdict

Full read-only export verified all six changed paths (the seventh allowed path
is unchanged from the existing commit), exact SHA and all three precommit gates.
The original producer remains checkout_rejected. Checked import requires the
pinned failed controller, closed workers, exact original packet and a separate
trace-bounded completed export turn. Usage of the original producer and export
are charged separately; temp staging verification permits GET only. Fresh normal
validation/review and GitHub CI remain required. QA runtime XZ has bounded decoded
size and 64 MiB decoder memory; isolated import and existing package tests pass.
The actual latest checkpoint is 27,774,286 decoded bytes / 924,460 stored bytes;
all 40 artifacts round-trip under the unchanged storage ceiling.

The published candidate remains at 002929c7... after the outer-tool timeout; no
validation pass was accepted. Timeout maintenance pins that failed native run,
session/job/head and exact task/config. It requires a closed original turn with
exit143, no PR, settled workers/effects and unchanged base/head. The rejected
turn and usage stay in history. A new job key runs the full pinned commands with
an explicit 600000 ms Bash timeout before normal review/CI. No scope or checks
were widened or removed.
