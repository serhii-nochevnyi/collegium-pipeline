# Out-of-band controls for a long manual start

Use a separate short paused automation per DEV project for status and a durable
cancel/drain mailbox. Only the long-start owner mutates its journal, interrupts
owned workers or settles capacity. Commands acknowledge acceptance separately from
application; cancel dominates drain. Publish timestamped snapshots and verify live
worker/native status when serving status. Reuse signed checkpoint RPC transport;
never route commands through the long controller's serialized queue or share its
SQLite across sandboxes. Keep deployment sidecar outside immutable task config.

Wire ordinary ticket and exact MCP start through the same channel. Legacy short
controls remain available when the main controller is idle. Scope the control
script to its project/owner with no repository/MCP grants. Signed publishes must
come from a verified running person/manual start; public controls also require a
server-verified person/manual run. Store one bounded snapshot/request per root.
Checkpoint before publish, apply shutdown before another delivery step, and keep
settling pending workers without accepting late results or launching new stages.
An in-flight step may finish before a request is observed; never claim instant stop.

Basic tests: mailbox monotonic/idempotent requests, wrong identity refusal and
loop settlement/no subsequent dispatch. Install shown green-CI plans on DEV. Live
acceptance: two fixed planning-only starts with a120s owned hold; status returns
while each start/worker is running, cancel interrupts, drain lets its worker finish,
no subsequent stages/PRs, claims released, no extra controller commands. Preserve
PR357 and both main refs; all automations paused. No effort or broad edge campaign.
