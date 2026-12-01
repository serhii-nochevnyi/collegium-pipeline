# One manual start to a reviewed green PR

Implement a bounded remote delivery loop shared by ordinary DEV ticket intake and
the separate MCP pilot. A start admits the existing immutable task, reconciles
recorded effects, repeatedly steps the same Delivery engine, checkpoints every
step and waits inside the installed automation. Keep prepare/import-jira as intake
only, all flags disabled at rest, existing terminal admissions unchanged, no merge.
The local operator submits once and only reads the original native run afterwards.

Increase only controller attempt limits to 4200s (platform supports 1..7200), with
a bounded delivery deadline and progress on stage changes. Existing worker budgets,
review gates, broker scope and recovery ownership stay intact. On policy/remote
failure do not create a replacement start or suppress an uncertain external action.
The same-automation queue means status/control requests wait behind a running start;
observe progress through the native run API. Separate out-of-band controls are not
part of this iteration; preserve the existing short prepare/control operations.

Verify basic start admission/terminal preservation and stage progression locally;
CI runs the whole suite. Install shown plans on DEV only. Service acceptance uses
one text fixture in personal pipeline repository, one POST then GET observations,
five real role sessions and exact-head green CI. Preserve PDF-16315 / PR357 and
all schedules paused. Do not rerun effort or fault campaigns.
