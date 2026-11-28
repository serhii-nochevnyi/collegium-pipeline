# Investigation MCP code review

GSD review performed inline per the no-delegation instruction. Scope: MCP source reader,
claim validation, intake/replay, evidence inspection, cloud wiring and bundle assembly.

Reviewed boundaries: native attempt-only auth, exact connection/URL/tool-schema pins,
controller-only read grants, immutable full responses versus excerpt coverage, age bounds,
per-reference and claim DEV/PROD/SHARED labels, no credential/payload publication, original
configuration digests and signed checkpoint artifacts, and idempotent volatile admission.

Resolved during review: reject non-string connection names and invalid pointer escapes
before network, recheck grant/URL metadata after in-flight reads, preserve a capture interval
rather than an ambiguous start-only timestamp, and distinguish selecting a response root
from displaying its entire contents. Existing Git-only claim contracts remain compatible.

Verification:41 focused investigation tests and29 bundle tests pass, including a complete
MCP-backed worker fixture and signed snapshot loss/recovery preserving the exact native
session/turn and raw MCP artifact without recapture. New native installation/service
results must be recorded separately; no live claim is implied by fixtures.

ADR0077 steering: read the accepted source at blobfcad33e069240550dd1e244252b56c77298f2a07.
Live Aranarium capabilities do not yet declare session_effort. Recorded a migration
contract covering session-scoped changes, pinned versus applied values, process echo,
conversation_lost, persistent effort, idempotent replay and multi-turn acceptance.
No speculative request field or relaxation of current runtime proof was introduced.

Native preflight correction: the control-key MCP-stub metadata route returned403.
Removed that redundant personal API dependency; the controller now uses only its pinned
automation grants, URL metadata and native attempt-scoped tools/list. Added a regression
asserting no /api/mcp-stubs request. No permission expansion or fallback was introduced.

Live quote correction follow-up: repeated Markdown line-count errors justified a
controller-derived citation_lines index (including explicit blank/non-citable lines).
The source catalog, snapshots and strict quote gates remain unchanged. Existing jobs
retain their original admitted packet when, and only when, every non-presentation field
matches; a presentation index cannot hide changed intake, feedback or revision. Three
new regressions cover offsets/blank lines, old in-flight replay without a duplicate,
and refusal of context drift.44 focused investigation tests pass.
