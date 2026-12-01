# Independent controls during a long DEV start

## Automatic recovery update — 30 November 2026

[Automatic recovery](DEV-AUTOMATIC-RECOVERY.md) is now installed and live-verified:
one start survived three controller process crashes and local cache losses, then
reached green PR21 with five sessions, one commit and one PR. Main/MCP controllers
are v28/v7; control v3. All 22 DEV automations remain paused. Physical executor
loss is contract-tested only. Earlier limitations and PR357-open observations
below describe the preceding acceptance snapshot. Final audit observed PR357
merged externally by serhii-nochevnyi at 18:09 Kyiv; this task did not merge it.


Installed main controller v27 and MCP controller v6 use separate paused short
control automations (v2) for status and durable cancel/drain requests. A command
never waits for the long controller's run to finish. Only that controller mutates
its SQLite journal, interrupts its owned workers and settles capacity. Task config
digests, scopes, worker bindings and checkpoint ownership remain unchanged.

## Live acceptance — 2026-11-30

Two planning-only native starts each launched one owned worker with a pinned120s
checkout hold. Commands were sent through the normal operator while both the start
and worker were running; the client routed them to the independent automation.

| Case | Active status response | Request response | Observed outcome |
| --- | --- | --- | --- |
| Cancel | 1.468s | 1.518s | Exactly one `user.interrupt` event; worker stopped18.912s after request; root cancelled and claims released |
| Drain | 1.659s | 1.600s | No interrupt; worker completed naturally118.460s after request; root drained and claims released |

Response times include the control item's wait plus native execution, measured by
platform timestamps. They are command acknowledgement times, not a promise of
instant stop. Requests apply at the next controller boundary; cancel dominated drain
in the contract test. A live intermediate drain status showed the worker and writer
still running, pending work and claims still held. Both final snapshots showed no
pending jobs or external effects, no next stage, no accepted late result and no PR.

The main controller history contains exactly the two service starts, with zero
status/cancel/drain runs queued behind them. Two unique worker sessions completed;
observed usage was37,625 cancel +58,401 drain tokens (including cache). No model/effort campaign, Jira write or service
commit/PR was made. Source/config publication is separate from these fixtures.

## Installed scope and safety

Source `55567988d6c8038b43d405ae72cf7932fe72c3cd`, [green CI415 tests](https://github.com/serhii-nochevnyi/collegium-pipeline/actions/runs/46451288961).
Both controller/control code sets were verified byte-for-byte against the bundle.
Control automations have the project's control key but no repository or MCP grant:

- Main project: `pipeline-live-control-v1`, `aut_ea0cc0a169b84858b681cef980aec3a3`.
- MCP project: `pipeline-mcp-live-control-v1`, `aut_5fde5fec378042e482a9557de245c49b`.

Signed snapshots require a running person/manual owner start. Public commands also
require server-verified person/manual origin in the same paused DEV project.
Snapshots are bounded below the5MB archive ceiling, timestamped and separate from
the original immutable admission config. Worker observations verify exact session,
turn, agent and project. Acceptance of a request is distinct from application;
status exposes both. There is no merge/deploy/Jira or arbitrary session-stop endpoint.

All18 original-project plus4 MCP-project automations are paused, all service turns
finished. PR357 remains open, unchanged at `a2d9b85e0082726880dc2eb34eff297682054f78`,
and unmerged; both main refs retain their pre-test values. The MCP deployment uses
the same verified channel/loop; paid active-worker acceptance ran only in the main
service repository, without replaying PDF-16315.

## Evidence and use

Machine proof: `reports/dev-live-control-verification.json`. Original starts,
control runs, active-hold traces, intermediate drain and final worker observations
are retained under `.local/live-control/`. [Operator instructions](DEV-MANUAL-OPERATOR.md)
explain automatic routing and the MCP control event. The prior [one-start proof](DEV-SINGLE-START.md)
remains intact. Killed-native-attempt continuation and epic/investigate long-start
orchestration remain separate work; this iteration adds controls for long ticket starts.
