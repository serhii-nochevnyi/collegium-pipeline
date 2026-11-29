# Checkpoint optimization and DEV session effort review

Inline review against the pre-change source and the live platform contract.

- Original full compressed checkpoint SHA and frozen config digests remain intact.
  Only exact reviewed store/helper hashes permit legacy pin compatibility; other
  file/permission/scope changes still fail admission.
- Owner/namespace/MAC/request identity checked before store operations. Delta
  transfer hash, reconstructed full hash, CAS parent and content hashes checked
  before head adoption. Interrupted uploads and quota refusal preserve readable head.
- Conservative aggregate filesystem staging budget is 4,500,000 bytes, including
  both snapshots, delta upload, per-file overhead and atomic write reserve. A new
  head commits before old files are pruned; a full cold download remains possible.
- Cached SQLite is copied with SQLite backup and artifact contents are reverified.
  Cache absence changes transfer size, never the restored identity.
- Manual crash test is restricted to a completed fixed synthetic service root and
  a persisted one-shot marker; it creates no paid investigation stages or sources.
- Session continuation is capability-gated and opt-in. Journal claims serialize
  unresolved local operations; message retries reuse one documented idempotency key.
  Unknown externally concurrent/manual changes remain a coordination boundary:
  control one session through one controller; independent reviews retain fresh sessions.
- Same-session effort proof uses immutable native execution stamp, trace-scoped
  echo/probe and exact approved model. DEV LiteLLM prefix normalization preserves
  the raw served model ID; billing interpretation is explicitly opt-in.
- DEV keys select only DEV origin. PROD configurations and private Claude workers
  stay pinned. No pilot, Jira write, automation resume, merge or new product PR.

Verification before publication: local full suite 356 passed before five additional
quota/origin tests; added tests individually passed; ruff and bundle validation are
recorded in the task. Live DEV low/high/low passed in one original session, with
unchanged agent configuration, remembered context and a zero-HTTP receipt replay.
Native installed crash/replay remains required before declaring storage complete.
