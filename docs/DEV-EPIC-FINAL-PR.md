# DEV final epic PR

Implementation and installed live verification are in progress. The final stage
reuses accepted child merge containment and independent combined-head validation
and review. It publishes an idempotent run-owned branch/PR through a separate
paused contributor-only App adapter. Service target is isolated at the original
seed; main remains unchanged. The PR stays open/unmerged and delivered=false.

Final CI must belong to the final PR's pull_request workflow at the exact head,
not to an older child or integration check on the same commit. Explicit final-pr
control and configured post-integration finalization share the same implementation.
Normal write intents/checkpoints and reconciliation prevent duplicate branches/PRs.
No pilot or effort campaign, all schedules paused.
