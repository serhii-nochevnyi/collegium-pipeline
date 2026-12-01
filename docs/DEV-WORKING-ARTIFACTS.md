# Opt-in working artifact transfer

working-artifacts is a ticket-only DEV profile for new tasks in the pipeline's own
repository. It inherits working-quality authority, budgets, models and commands,
adding only candidate_export=true. Historical profiles and their digests remain
unchanged and stay in the recovery registry. Default/legacy jobs remain inline.

The Claude implementation/fixer edits its pinned checkout and invokes a hashed
exporter that runs the admitted precommit commands. It reads the manifest and all
bounded compressed parts through the authenticated Read tool, then returns a short
reference instead of transcribing file bodies. The controller checks the actual
Bash/Read evidence, command identities, hashes, sizes and complete parts before
recovering exact UTF-8 bytes. The broker still enforces the final path ceiling.
Normal independent validation, review and actual PR CI remain required. Persisted
worker packets are replayed unchanged after interruption or source updates.

Planning and quality stages do not export candidates. Only the supported Claude
Bash/Read harness can opt in. Initial support covers regular UTF-8 additions/edits;
exports containing deletions or renames requiring deletion fail closed, without
partial publication. Use working-quality for those tasks. No wider repository or
path scope, new credentials, MCP grants, model or effort setting is introduced.

The bundle packages both transfer modules and the new settings only when the
explicit working-artifacts marker and working/quality prerequisites are present.
Source unit/build checks do not claim a live working-artifacts acceptance. This
increment is uninstalled: DEV remains on merged main e4ea2f6 until a later explicit
merge/install. All automations stay paused; PR895 and PROD remain untouched.

Tracked changes are enumerated against pinned HEAD with NUL-delimited paths and
rename detection disabled; staged files cannot be silently omitted. Real Git
regressions cover staged plus unstaged edits and staged deletion/rename refusal.
Frozen older QA packets are replayed unchanged; new jobs receive the fixed exporter.
