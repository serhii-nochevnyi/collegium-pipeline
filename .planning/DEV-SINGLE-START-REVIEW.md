# Review — one-start delivery

Inline review: shared drive loop uses the existing Delivery state machine, independent
review and exact-head CI gates. It cannot merge or relax broker paths/model/effort
policy. It checkpoints after each step and emits progress only when state changes.
A paused or terminal admission returns without dispatch. Deadline stops owned workers
and preserves the original run for inspection; uncertain transport failures propagate.
Start requires person/manual platform origin and the controller remaining paused on
DEV. Prepare/import operations preserve their historical admission-only behavior.

MCP pilot uses the same loop but retains its exact Jira snapshot/path gate, so PR357
and its admission/config remain unchanged. Recovery origin and lost-attempt history
classification include start. New runtime is packaged in both installed controllers;
attempt limit 4200 covers the existing 3600 delivery deadline plus checkpoint time.
Same-automation queued cancel/status is a known operational limitation of this bounded
long-run version, documented rather than claiming concurrent manual controls.

Targeted tests cover real stage progression, red/fix/green, terminal no-write repeat,
paused admission, canonical API start/prepare routing, pilot scope and recovery. No
new effort/fault campaign. Live acceptance will submit exactly one service start and
only GET its native result, checking all schedules paused and both main refs unchanged.

Accepted live: one v25 start,5 sessions,PR20 exact-head green,416.374s.
Final nonzero outcomes tested locally/CI and installed as v26/MCPv5; drive unchanged.
Evidence distinguishes tested v25 core from final v26 failure-status refinement.
