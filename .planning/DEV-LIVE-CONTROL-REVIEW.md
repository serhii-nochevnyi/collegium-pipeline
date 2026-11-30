# Inline review — independent long-start controls

Independent control state has one writer at a time (its own short automation queue)
while only the long controller writes SQLite. Signed publication checks a running
person/manual owner start; controls check their own person/manual origin. Same
project/paused owner, code digest and no repository/MCP grants are checked. Commands
are monotonic (cancel dominates drain) and acceptance differs from application.
Snapshots follow checkpoints; live worker status verifies session/turn/agent/project.
Storage is bounded below5MB; unavailable controls fail before another dispatch.

Loop checks requests before each Delivery step, uses existing interrupt/late-result
accounting/capacity settlement, and keeps polling until cancelled/drained. Requests
cannot undo an already in-flight external step, so immediate total quiescence is not
claimed. Immutable task config stays unchanged: deployment sidecars bind the new
control automation. Existing terminal admissions and legacy idle controls survive.

Tests exercise live status, request idempotence/escalation, wrong owner MAC refusal,
late-result discard/no next stage and client routing away from a busy writer. Basic
live acceptance is two120s planning-only workers: cancel and drain. No fault/effort
campaign or product publication is needed; PR357 and both main refs must be preserved.

Accepted live: two120s held planning workers, separate status and cancel/drain
runs returned while owner running; cancel interrupt event vs no-interrupt drain.
Commands acknowledged in1.47–1.66s, settlement verified independently.18+4paused,
PR357 and main refs unchanged. Runtime/source/legacy config hashes checked.
